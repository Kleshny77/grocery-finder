"""Read branch-specific offers from Edadeal’s public shopping interface."""
import asyncio
import json
import math
import re
from pathlib import Path
from time import monotonic
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx

from .budget import BudgetExceeded
from .models import Nutrition, Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, convert_amount, distance, finalize_offer, radius_bounds
from .ranking import cola_search_terms, normalized_address, relevance

BASE = "https://search.edadeal.io/api/v4/"
PUBLISHED_WINDOW_LIMIT = 600
RETAILER = "94d98382-42c3-11e6-9419-52540010b608"
# Discovered by matching a price-map row to its complete street address.
# Physical outlets identified using shop cards, local maps and retailer listings.
# Local keys other than known SAP codes are only used to group offers in this app.
BRANCHES = {
    "37PB": ("Амурская улица, 1А, корп. 3", 55.80830824, 37.76008857, "6d2c82ba-205b-4015-91e2-24593b02b849"),
    "33BA": ("Амурская улица, 1А, корп. 1", 55.807769, 37.758272, None),
    "3ALS": ("Щёлковское шоссе, 9", 55.80508199, 37.75947845, None),
    "G945": ("Щёлковское шоссе, 4", 55.80396151, 37.7598524, "14acfbe8-5565-49c1-8d70-0439a3bf6835"),
    "30GK": ("Щёлковское шоссе, 12, корп. 3", 55.80611337, 37.7691297, "9862ffc6-6984-48b4-8fb1-bf0f74a32ec2"),
    "5179": ("Сиреневый бульвар, 1, корп. 5", 55.80284269, 37.76400266, "9f197a6e-3a89-4e5c-90cd-149bdce40083"),
    "3B98": ("Тагильская улица, 3, корп. 4", 55.81617345, 37.75896617, None),
    "D184": ("Никитинская улица, 22А, стр. 1", 55.80587704, 37.7743753, "d9a8f19f-7cfd-4740-b4d4-e57ff65ee5cb"),
    "34VO": ("Тагильская улица, 4В", 55.81667319, 37.75393753, "b607dfb4-062b-498f-b123-385cd6f77394"),
}
# Keep the fallback's denominator aligned with the expanded official locator.
# An unmapped branch remains visible; it never inherits another branch's price.
BRANCHES.update({r['code']: (r['address'], r['latitude'], r['longitude'], r.get('shop_uuid'))
                 for r in json.loads(Path(__file__).with_name('pyaterochka-branches.json').read_text())})
# SAP identities and coordinates cross-checked against X5 /cita/v1/stores/map
# on 2026-11-14. Edadeal's own address spelling is retained for its read-back.
SHOPS = {code: (shop, "Москва, " + address) for code, (address, _, _, shop) in BRANCHES.items() if shop}



# Nutrition comes only from the current response. Historical name-matched
# labels differed from today's native product card and must not be reused.


class EdadealStoreReader:
    def __init__(self, transport):
        self.http = transport.http
        self.runtime = getattr(transport, 'runtime', None)

    async def get(self, path, params, req):
        response = await self.http.get(BASE + path, params=params, timeout=9, headers={
            "x-platform": "touch", "x-locality-geoid": "213", "x-locality-countrygeoid": "225",
            "x-position-latitude": str(req.location.latitude), "x-position-longitude": str(req.location.longitude),
        })
        response.raise_for_status()
        return response.json()

    async def read_store_catalog(self, req, code, shop, address, *, retailer, source, store_name,
                                 scan=False, start_offset=0, max_pages=2, segment_uuid=None):
        card = await self.get("shops/" + shop, {}, req)
        if (card.get("shopUuid") != shop or card.get("retailerUuid") != retailer
                or normalized_address(card.get("address")) != normalized_address(address)):
            raise ValueError("Retailer or store address changed")
        metres = distance(req.location.latitude, req.location.longitude, card["lat"], card["lon"])
        store = Store(id=code, name=store_name, address=card["address"], latitude=card["lat"],
                      longitude=card["lon"], distance_m=metres)
        if metres > req.location.radius_m:
            return SourceResult(source=source, status="unsupported_region", stores=[store],
                                message="Выбранный магазин за пределами радиуса.")
        # An exact search must round-trip both filters. A city-wide response cannot
        # establish a local price even when its results belong to the right chain.
        offers = {}
        total = 0
        page_size = min(req.per_source_limit, 80)
        stamp = now()
        truncated = False
        seen_rows = set()
        pages_read = 0
        future = expired = unsupported = 0
        duplicate_rows = 0
        stop_reason = None
        moment = datetime.fromisoformat(stamp).timestamp() * 1000
        initial_total = None
        next_offset = start_offset
        segments = []
        for term in ([''] if scan else cola_search_terms(req.query)):
            for offset in range(start_offset, start_offset + max_pages * page_size, page_size):
                params = {"text": term, "shopUuid": shop, "retailerUuid": retailer,
                    "limit": page_size, "offset": offset, "addContent": "true", "excludeAlcohol": "true"}
                if segment_uuid:
                    params["segmentUuid"] = segment_uuid
                try:
                    data = await self.get("search", params, req)
                except (BudgetExceeded, httpx.TransportError, httpx.HTTPStatusError) as error:
                    retryable = (not isinstance(error, httpx.HTTPStatusError)
                                 or error.response.status_code in {429, 500, 502, 503, 504})
                    if not scan or not pages_read or not retryable:
                        raise
                    next_offset = offset
                    stop_reason = stop_reason or ('request_budget' if isinstance(error, BudgetExceeded) else 'page_read_failed')
                    truncated = True
                    break
                selection = json.loads(data["facet"]["request"])
                filters = selection["filters"]
                if (filters.get("s_shop_uuid") != [shop] or filters.get("s_retailer_uuid") != [retailer]
                        or segment_uuid and filters.get("s_segment_uuid") != [segment_uuid]
                        or selection.get("text", "").casefold().strip() != term.casefold().strip()):
                    raise ValueError("Unscoped search response")
                total = int(data["total"])
                if not isinstance(data.get('items'), list) or total < 0 or len(data['items']) > page_size:
                    raise ValueError('Invalid catalog page')
                if segment_uuid and any(segment_uuid not in (row.get('segmentUuids') or [])
                                        for row in data['items'] if isinstance(row, dict) and row.get('itemType') == 'offer'):
                    raise ValueError('Category mismatch in catalog rows')
                if scan:
                    if initial_total is None:
                        initial_total = total
                        entities = data.get('entities')
                        categories = (entities.get('segments') or []) if isinstance(entities, dict) else []
                        segments = [{k: row.get(k) for k in ('uuid','name','level','count','parentUuid')}
                                    for row in categories if isinstance(row, dict) and row.get('uuid')
                                    and isinstance(row.get('count'), int) and row['count'] > 0]
                    elif initial_total != total:stop_reason = 'catalog_changed'
                    page_ids = [str(r['uuid']) for r in data['items'] if isinstance(r, dict) and r.get('uuid')]
                    ids = set(page_ids)
                    if ids and ids.issubset(seen_rows):
                        stop_reason = 'repeated_page'
                        truncated = True
                        break
                    duplicate_rows += len(page_ids) - len(ids - seen_rows)
                    if ids.intersection(seen_rows) and stop_reason is None:
                        stop_reason = 'overlapping_pages'
                    seen_rows.update(ids)
                pages_read += 1
                next_offset = offset + len(data['items'])
                if scan and len(data['items']) < page_size and next_offset < total:
                    stop_reason = 'short_page'
                for row in data["items"]:
                    offer = parse_offer(row, store, stamp, retailer=retailer, source=source)
                    if scan and offer is None:
                        period = promotion_period(row, moment)
                        if period == 'future':
                            future += 1
                        elif period == 'expired':
                            expired += 1
                        else:
                            unsupported += 1
                    if offer and (scan or relevance(offer, req)):
                        offers[offer.id] = offer
                # A partially overlapping page still contains useful rows.
                # Read later pages once, but keep the incomplete-pass marker.
                if (scan and stop_reason not in {None, 'overlapping_pages'}) or offset + page_size >= total or (not scan and len(offers) >= req.per_source_limit) or not data["items"]:
                    break
            truncated |= offset + page_size < total
        selected = list(offers.values()) if scan else list(offers.values())[:req.per_source_limit]
        if scan and start_offset == 0 and not truncated and len(seen_rows) != total and stop_reason is None:
            stop_reason = 'missing_rows'
        if stop_reason:
            truncated = True
        if stop_reason and stop_reason not in {'request_budget', 'page_read_failed'}:
            next_offset = 0
        capped = total >= PUBLISHED_WINDOW_LIMIT
        window_complete = not truncated and stop_reason is None
        scan_evidence = ({'catalog_scan': {'kind': 'published_promotions', 'complete': window_complete and not capped and start_offset == 0,
            'from_offset': start_offset, 'next_offset': next_offset if truncated or stop_reason else None,
            'pages_read': pages_read, 'total_reported': total, 'unique_rows': len(seen_rows),
            'window_limited': capped, 'segment_uuid': segment_uuid, 'available_segments': segments,
            'duplicate_rows': duplicate_rows,
            'future_rows': future, 'expired_rows': expired, 'unsupported_rows': unsupported,
            'payable_offers': sum(not o.price_is_reference_only for o in selected),
            'reference_only': sum(o.price_is_reference_only for o in selected),
            'stop_reason': stop_reason, 'excludes_alcohol': True}} if scan else {})
        if scan and getattr(self, 'runtime', None) and pages_read:
            from .catalog_progress import CatalogProgress
            scope = 'Категория издателя ' + segment_uuid if segment_uuid else ''
            CatalogProgress(self.runtime).record(source, store.model_dump(), 'edadeal', scope, seen_rows,
                offset=start_offset, next_offset=scan_evidence['catalog_scan']['next_offset'],
                total=total, complete=window_complete and not capped, error=stop_reason, pages_read=pages_read)
        return SourceResult(source=source, status="partial", read_method="api", offers=selected,
            stores=[store], observed_at=stamp, truncated=(truncated or scan and capped or len(offers) > len(selected)),
            message=f"Едадил, {store_name} по адресу {store.address}. Остатки и время последней смены цен неизвестны.",
            browser_evidence={"catalog_channel": "edadeal", "shop_uuid": shop, "store_code": code,
                              "catalog_search_total": total, "context_method": "retailer_shop_card_and_search_filter", **scan_evidence})


class Edadeal(EdadealStoreReader):
    def __init__(self, transport):
        super().__init__(transport)
        self.discovery_file = transport.runtime / "edadeal-branches.json"
        self.discovered = {}
        self.discovery_checks = {}
        try:
            saved = json.loads(self.discovery_file.read_text())
            for code, uid in saved.items():
                if code in BRANCHES and BRANCHES[code][3] is None:
                    self.discovered[code] = str(UUID(uid))
        except (OSError, AttributeError, TypeError, ValueError):
            pass

    async def discover(self, req, unknown):
        """Look for additional address-matched shops on the public map of current offers."""
        lat, lon = req.location.latitude, req.location.longitude
        term = cola_search_terms(req.query)[0]
        key = (round(lat, 4), round(lon, 4), req.location.radius_m, tuple(unknown), term)
        if self.discovery_checks.get(key, 0) > monotonic():
            return
        self.discovery_checks = {k: until for k, until in self.discovery_checks.items() if until > monotonic()}
        self.discovery_checks[key] = monotonic() + 3600
        try:
            north, _, west, _ = radius_bounds(lat, lon, req.location.radius_m)
            tile_map, products = await asyncio.gather(
                self.get("map", {"centerLat": lat, "centerLon": lon, "boundLat": north,
                    "boundLon": west, "fillCoef": 80}, req),
                self.get("search", {"text": term, "retailerUuid": RETAILER, "limit": 20,
                    "addContent": "true", "offset": 0}, req))
            tiles = tile_map["ids"]
            ids = [r["uuid"] for r in products["items"] if r.get("itemType") == "offer"
                   and r.get("partner", {}).get("uuid") == RETAILER][:4]
            for uid in ids:
                result = await self.get("map/tiles", {"id": tiles, "itemType": "offer", "itemUuid": uid}, req)
                for tile in result["tiles"]:
                    for shop in tile["shops"]:
                        if shop.get("retailerUuid") != RETAILER:
                            continue
                        for code in unknown:
                            addr, y, x, _ = BRANCHES[code]
                            if (normalized_address(shop["address"]) == normalized_address(addr)
                                    and distance(y, x, shop["lat"], shop["lon"]) < 220):
                                self.discovered[code] = str(UUID(shop["shopUuid"]))
                if all(code in self.discovered for code in unknown):
                    break
            if self.discovered:
                temp = self.discovery_file.with_suffix(".tmp")
                temp.write_text(json.dumps(self.discovered))
                temp.replace(self.discovery_file)
        except (BudgetExceeded, KeyError, TypeError, ValueError, OSError, httpx.HTTPError):
            return

    async def search(self, req):
        if req.pyaterochka_store in SHOPS:
            return await self.search_shop(req, req.pyaterochka_store)
        unknown = [code for code, (_, lat, lon, uid) in BRANCHES.items()
                   if not uid and code not in self.discovered and req.pyaterochka_store in (None, code)
                   and distance(req.location.latitude, req.location.longitude, lat, lon) <= req.location.radius_m]
        if unknown:
            await self.discover(req, unknown)
        gate = asyncio.Semaphore(3)
        coverage = []
        async def collect(code, row):
            address, lat, lon, shop = row
            metres = distance(req.location.latitude, req.location.longitude, lat, lon)
            if metres > req.location.radius_m or req.pyaterochka_store not in (None, code):
                return []
            status = {"store_id": code, "address": "Москва, " + address, "distance_m": metres,
                      "state": "unmapped", "matched": 0}
            coverage.append(status)
            if shop is None and code not in self.discovered:
                return []
            async with gate:
                try:
                    result = await self.search_shop(req, code)
                except BudgetExceeded:
                    status["state"] = "not_checked"
                    return []
                except (ValueError, KeyError, TypeError, httpx.HTTPError):
                    status["state"] = "unavailable"
                    return []
            status.update(state="offers" if result.offers else "no_matches", matched=len(result.offers),
                          truncated=result.truncated)
            return result.offers
        groups = await asyncio.gather(*(collect(code, row) for code, row in BRANCHES.items()))
        offers = [offer for group in groups for offer in group]
        return SourceResult(source="pyaterochka", status="partial", read_method="api", offers=offers,
            stores=[Store(id=r['store_id'], name='Пятёрочка', address=r['address'],
                latitude=BRANCHES[r['store_id']][1], longitude=BRANCHES[r['store_id']][2],
                distance_m=r['distance_m']) for r in coverage],
            truncated=any(r.get("truncated") or r['state'] in {'unmapped', 'unavailable', 'not_checked'} for r in coverage),
            browser_evidence={"branches": coverage, "catalog_channel": "edadeal", "scope": "published_offers"},
            message="Едадил: поиск по известным филиалам Пятёрочки; непривязанные и неответившие точки указаны отдельно.")

    async def search_shop(self, req, code):
        if code in SHOPS:
            shop, address = SHOPS[code]
        else:
            shop = self.discovered[code]
            address = "Москва, " + BRANCHES[code][0]
        return await self.read_store_catalog(req, code, shop, address, retailer=RETAILER,
                                             source="pyaterochka", store_name="Пятёрочка")


def valid_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def promotion_period(row, moment):
    if not isinstance(row, dict):
        return 'invalid'
    start, end = row.get('dateStart'), row.get('dateEnd')
    if any(v is not None and not valid_number(v) for v in (start, end)):
        return 'invalid'
    if start and end and start > end:
        return 'invalid'
    if start and start > moment:
        return 'future'
    if end and end < moment:
        return 'expired'
    return 'current'


def promotion_valid_until(row):
    end = row.get('dateEnd')
    if not end or not valid_number(end):
        return None
    try:
        # dateEnd is an inclusive epoch-millisecond endpoint. The common
        # expiry contract uses an exclusive datetime; retain its last instant.
        return (datetime.fromtimestamp(end / 1000, timezone.utc) + timedelta(microseconds=1)).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def parse_offer(row, store, stamp, *, retailer=RETAILER, source="pyaterochka"):
    if (not isinstance(row, dict) or not isinstance(row.get("partner"), dict) or not clean(row.get("title"))
            or row.get("itemType") != "offer" or row.get("onlineRetailer") is not False
            or row.get("partner", {}).get("uuid") != retailer):
        return None
    moment = datetime.fromisoformat(stamp).timestamp() * 1000
    if promotion_period(row, moment) != "current":
        return None
    prices = row.get("priceData") or {}
    if not isinstance(prices, dict) or not isinstance(prices.get("meta"), dict) or prices["meta"].get("currencyCode") != "RUB":
        return None
    value = prices.get("new") or {}
    if not isinstance(value, dict) or value.get("type") != "value" or not valid_number(value.get("value")) or value["value"] <= 0:
        return None
    try:
        uid = str(UUID(row["uuid"]))
    except (KeyError, TypeError, ValueError):
        return None
    title = clean(row["title"])
    amount, unit = convert_amount(row.get("quantity"), row.get("quantityUnit"))
    # The feed sometimes appends an incorrect auto-generated unit to the retail
    # title (e.g. "180г, 180 мл"). Prefer the original package declaration.
    name, sep, suffix = title.rpartition(", ")
    primary, primary_unit = amount_from_name(name)
    if sep and primary and re.fullmatch(r"\d+(?:[.,]\d+)?\s*(?:г|мл|л|кг)", suffix):
        title, amount, unit = name, primary, primary_unit
    new = value["value"]
    old_entry = prices.get("old")
    old = None
    if old_entry:
        if not isinstance(old_entry, dict) or old_entry.get("type", "value") != "value" or not valid_number(old_entry.get("value")):
            return None
        old = old_entry["value"]
    labels = json.dumps(row.get("rankedLabels") or {}, ensure_ascii=False).lower()
    flags = labels + " " + str(row.get("conditions") or "").lower()
    if re.search(r"от\s*\d+\s*шт|при покупке|[2-9]\s*\+\s*[1-9]|на второй", flags):
        return None
    loyalty = any(word in flags for word in ("по карте", "с картой", "loyalty", "клубная цена"))
    price_note = None
    published_new = new
    if (row.get("discountPercent") or old and old > new) and not loyalty:
        # Keep an old price for inspection, never as a current payable price.
        if not isinstance(old, (float, int)) or old < new:
            return None
        price_note = (f"Акционная цена в ленте: {new / 100:g} ₽, но её условия не раскрыты. "
                      f"Зачёркнутая цена {old / 100:g} ₽ сохранена только справочно; "
                      "текущая цена без условий отдельно не подтверждена.")
        new = old
    url = f"https://edadeal.ru/moskva/offers/{uid}"
    nutrition = Nutrition()
    links = [url]
    # A shared catalog product ID identifies the same SKU across store-specific offer IDs.
    skus = row.get("skuUuids") or []
    product_key = skus[0] if isinstance(skus, list) and len(skus) == 1 and isinstance(skus[0], str) else None
    return finalize_offer(Offer(id=uid, catalog_product_id=product_key, source=source, sales_channel="edadeal", store=store,
        name=title, amount=amount, amount_unit=unit, url=url, nutrition=nutrition, evidence_urls=links, fulfillment="pickup",
        store_context_verified=True, availability="unknown", observed_at=stamp, price_rub=new / 100,
        price_valid_until=promotion_valid_until(row),
        requires_loyalty=loyalty, price_is_reference_only=price_note is not None,
        regular_price_rub=old / 100 if isinstance(old, (int, float)) and old > new and price_note is None else None,
        metrics={"publisher_promotion": {"advertised_price_rub": published_new / 100,
                 "advertised_regular_rub": old / 100, "terms_verified": False}} if price_note else {},
        warnings=["Цена по данным Едадила для этого филиала. Наличие на полке неизвестно."] + ([price_note] if price_note else [])))
