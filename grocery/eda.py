"""Live X5 catalogs via Yandex Eda's own public web-client API; no browser/model."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlencode
import httpx
from .budget import BudgetClient

from .models import Nutrition, Offer, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number
from .preferences import EXCLUDED_SALES_CHANNELS, EDA_EXCLUSION_REASON
from .ranking import cola_search_terms, relevance

BASE = "https://eda.yandex.ru"


def nutrition(payload):
    result = Nutrition()
    names = {"белки": "protein", "жиры": "fat", "углеводы": "carbs", "ккал": "kcal",
             "клетчатка": "fiber", "пищевые волокна": "fiber"}
    for block in payload.get("detailed_data", []):
        data = block.get("payload") or {}
        title = clean(data.get("title", "")).lower()
        if block.get("type") == "header":
            result.basis = "100g" if re.search(r"100\s*(?:грамм|г\b)", title) else "100ml" if re.search(r"100\s*(?:миллилитр|мл\b)", title) else "unknown"
        if block.get("type") == "energy_values" and result.basis != "unknown":
            labels = []
            for item in data.get("energy_values", []):
                key = names.get(clean(item.get("name", "")).lower())
                value = clean(item.get("value", ""))
                match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(?:г|g|ккал)?", value)
                if key and match:
                    setattr(result, key, float(match[1].replace(",", ".")))
                    labels.append(f"{key}: {value}")
            result.evidence = "На 100 " + ("г" if result.basis == "100g" else "мл") + "; " + "; ".join(labels)
            break
    return result


class EdaCatalog:
    background_http = True
    id = ""
    brand = ""
    def __init__(self, transport):
        self.t = transport
        if not hasattr(transport, "eda_gate"):
            transport.eda_gate = asyncio.Semaphore(3)

    async def read(self, http, url, *, method="GET", **kwargs):
        async with self.t.eda_gate:
            response = await http.request(method, url, **kwargs)
            response.raise_for_status()
            return response.json()

    async def resolve(self, req, http):
        raw = await self.read(http, BASE + "/eats/v1/eats-catalog/v2/brand/place", params={
            "brand_slug": self.brand, "latitude": req.location.latitude,
            "longitude": req.location.longitude, "shippingType": "delivery"})
        found = raw["payload"]["foundPlace"]
        place = found["place"]
        if place.get("brand", {}).get("slug") != self.brand:
            raise ValueError("Brand context mismatch")
        coords = place["address"]["location"]
        metres = distance(req.location.latitude, req.location.longitude, coords["latitude"], coords["longitude"])
        backend_distance = number(found.get("locationParams", {}).get("distance"))
        # Native backend distance is an independent readback of the requested geo context.
        if backend_distance is None or abs(backend_distance * 1000 - metres) > max(150, metres * .02):
            raise ValueError("Backend catalog location not verified")
        store = Store(id=str(place["id"]), name=place["name"], address=place["address"]["short"],
            latitude=coords["latitude"], longitude=coords["longitude"], distance_m=metres)
        if not store.address or not place.get("slug"):
            raise ValueError("Missing selected catalog store")
        return place, store

    async def search(self, req):
        if "yandex_eda" in EXCLUDED_SALES_CHANNELS:
            return SourceResult(source=self.id, status="disabled", message=EDA_EXCLUSION_REASON)
        # Keep anonymous store/session selection isolated between brands.
        async with BudgetClient(timeout=18, follow_redirects=True, headers={
            "Accept-Language": "ru-RU", "Cache-Control": "no-cache", "Pragma": "no-cache"}) as http:
            return await self._search(req, http)

    async def _search(self, req, http):
        place, store = await self.resolve(req, http)
        slug = place["slug"]
        url = BASE + "/retail/" + self.brand + "?" + urlencode({"placeSlug": slug})
        raw = await self.read(http, BASE + "/api/v1/menu/search", method="POST", json={
            "place_slug": slug, "text": cola_search_terms(req.query)[0],
            "location": {"lat": req.location.latitude, "lon": req.location.longitude}})
        if not isinstance(raw.get("blocks"), list):
            raise ValueError("Invalid catalog search response")
        observed = now()
        rows = [row for block in raw["blocks"] if block.get("type") == "categories_products"
                for row in (block.get("payload") or {}).get("products", [])]
        offers = {}
        for row in rows:
            uid = row.get("public_id") or row.get("uid")
            price = number(row.get("decimalPrice"))
            regular = price
            promotional = number(row.get("decimalPromoPrice"))
            types = {p.get("type") for p in row.get("promoTypes", [])}
            if promotional and price and promotional < price and "price_discount" in types:
                price = promotional
            if not uid or not price or price <= 0:
                continue
            stock = number(row.get("inStock"))
            offer = finalize_offer(Offer(id=str(uid), source=self.id, sales_channel="yandex_eda",
                name=clean(row.get("name")), url=url, price_rub=price, regular_price_rub=regular,
                store=store, fulfillment="delivery_candidate", store_context_verified=True,
                catalog_context_verified=True, catalog_verified_address=req.location.address,
                stock=stock, availability="unavailable" if row.get("available") is False or stock == 0 else "unknown",
                observed_at=observed, evidence_urls=[url],
                warnings=["Каталог и цены Яндекс Еды; цены полки и прямого приложения X5 могут отличаться."]))
            if offer.amount is None and row.get("weight"):
                from .normalize import amount_from_name
                offer.amount, offer.amount_unit = amount_from_name(str(row["weight"]))
                offer = finalize_offer(offer)
            if relevance(offer, req):
                offers[offer.id] = offer
        ordered = sorted(offers.values(), key=lambda o: (o.unit_price is None, o.unit_price or float("inf")))
        selected = ordered[:req.per_source_limit]
        # A small bounded label pass, not a catalog crawl. Detail includes native place readback.
        targets = selected[:6]
        gate = asyncio.Semaphore(3)
        async def label(offer):
            async with gate:
                try:
                    detail = await self.read(http, BASE + "/api/v2/menu/product", method="POST", json={
                        "place_slug": slug, "product_public_id": offer.id, "with_categories": True,
                        "location": {"latitude": req.location.latitude, "longitude": req.location.longitude}, "from_search": True})
                    if detail.get("place", {}).get("brand_slug") != self.brand or detail.get("menu_item", {}).get("public_id") != offer.id:
                        return
                    offer.nutrition = nutrition(detail)
                except Exception:
                    pass
        await asyncio.gather(*(label(offer) for offer in targets))
        # Re-read the selected catalog, not the service's next courier-routing choice.
        # The latter can legitimately change with slots/load while this catalog stays valid.
        exact = await self.read(http, BASE + "/eats/v1/retail-catalog/v1/shop", method="POST", json={
            "slug": slug, "location": {"lat": req.location.latitude, "lon": req.location.longitude},
            "shipping_types": ["delivery"]})
        confirmed = exact["found_shop"]["shop"]
        point = confirmed["address"]["location"]
        if (confirmed.get("slug") != slug or confirmed.get("brand", {}).get("slug") != self.brand or
            abs(point["lat"] - store.latitude) > .0001 or abs(point["lon"] - store.longitude) > .0001):
            raise ValueError("Selected catalog readback mismatch")
        return SourceResult(source=self.id, status="partial", offers=selected, stores=[store], observed_at=observed,
            truncated=True, read_method="api", message="Живой каталог через Яндекс Еду для координат адреса. Это цены этого канала; КБЖУ читаются максимум у шести вариантов. Тариф и оформление доставки не проверяются.",
            browser_evidence={"sales_channel": "yandex_eda", "catalog_store_id": store.id, "catalog_store_slug": slug,
                              "target_latitude": req.location.latitude, "target_longitude": req.location.longitude,
                              "context_method": "native_brand_router_and_distance_readback"})


class PyaterochkaEda(EdaCatalog):
    id = "pyaterochka"
    brand = "paterocka"


class PerekrestokEda(EdaCatalog):
    id = "perekrestok"
    brand = "perekrestok"


class VkusvillEda(EdaCatalog):
    id = "vkusvill"
    brand = "vkusvill"


class LentaEda(EdaCatalog):
    id = "lenta"
    brand = "lenta"


class MetroEda(EdaCatalog):
    id = "metro"
    brand = "metro_giper"


class MonetkaEda(EdaCatalog):
    id = "monetka"
    brand = "monetka_ritejl"


class AzbukaEda(EdaCatalog):
    id = "azbuka"
    brand = "azbuka_vkusa"

    async def search(self, req):
        result = await super().search(req)
        for offer in result.offers:
            offer.warnings = ["Цена канала Яндекс Еды выбранного филиала Азбуки вкуса; цена полки и прямого сайта не подтверждена."]
        return result


class MultiCatalog:
    """Preserve direct/in-store offers alongside a separately labelled delivery channel."""
    background_http = True

    def __init__(self, source, direct, eda, edadeal=None):
        self.edadeal = edadeal
        self.id, self.direct, self.eda = source, direct, eda
        self.background_http = getattr(direct, "background_http", True)

    async def search(self, req):
        from .edadeal import BRANCHES
        exact = req.pyaterochka_store and self.id == "pyaterochka"
        nearby = req.pyaterochka_store == "nearby"
        retail_request = req.model_copy(update={"pyaterochka_store": None}) if nearby else req
        use_edadeal = self.edadeal and (not exact or nearby or req.pyaterochka_store in BRANCHES) and req.catalog_only
        if exact and not use_edadeal:
            return await self.direct.search(retail_request)
        calls = [self.direct.search(retail_request)]
        if self.eda is not None and not exact and "yandex_eda" not in EXCLUDED_SALES_CHANNELS:
            calls.append(self.eda.search(req))
        if use_edadeal:
            calls.append(self.edadeal.search(retail_request))
        # Preserve the direct provider's precise failure and scope when every
        # optional channel is excluded. Waiting for another worker must not
        # consume the read deadline; background_http follows the direct adapter.
        if len(calls) == 1:
            return await calls[0]
        from .budget import Budget, current_budget, source_deadline
        shared = current_budget.get()
        deadline = source_deadline.get()
        channel_limited = False

        async def read_channel(call, primary):
            nonlocal channel_limited
            token = None
            if shared and not primary:
                # The publisher starts before a native session is ready. Reserve requests for the native price.
                cap = max(1, (shared.limit - shared.used) // (len(calls) + 1))
                secondary = Budget(cap, parent=shared)
                token = current_budget.set(secondary)
            try:
                if deadline is None:
                    return await call
                remaining = max(0.01, deadline - asyncio.get_running_loop().time() - 1.5)
                return await asyncio.wait_for(call, remaining)
            except asyncio.TimeoutError:
                channel_limited = True
                raise
            finally:
                if token is not None:
                    channel_limited |= secondary.exhausted
                    current_budget.reset(token)

        results = await asyncio.gather(*(read_channel(c, i == 0) for i, c in enumerate(calls)), return_exceptions=True)
        direct_result = results[0]
        direct_status = direct_result.status if isinstance(direct_result, SourceResult) else "error"
        valid = [r for r in results if isinstance(r, SourceResult) and r.status in ("ok", "partial")]
        if not valid:
            if isinstance(direct_result, SourceResult):
                return direct_result
            return SourceResult(source=self.id, status="error", message="Ни один фоновый канал не вернул каталог.")
        branch_map = {}
        states = {"offers": 4, "no_matches": 3, "unavailable": 2, "unmapped": 1}
        for result in valid:
            for row in result.browser_evidence.get("branches", []):
                previous = branch_map.get(row["store_id"])
                if previous is None or states.get(row["state"], 0) > states.get(previous["state"], 0):
                    branch_map[row["store_id"]] = row
        branches = list(branch_map.values())
        offers = {(o.sales_channel, o.store.id if o.store else None, o.id): o for r in valid for o in r.offers}
        stores = {s.id: s for r in valid for s in r.stores}
        channels = sorted({o.sales_channel for o in offers.values()})
        message = "Каналы с товарами: " + ", ".join(channels) + "."
        if self.id == 'dobryninsky' and 'dobryninsky_online_pickup' in channels:
            message = 'Прямой интернет-каталог самовывоза Добрынинского; акции Едадила, если получены, показаны отдельным каналом. Полный ассортимент, кассовая цена и физические остатки не подтверждены.'
        elif self.id == "pyaterochka" and channels == ["yandex_eda"]:
            message = "Розничные цены Пятёрочки не получены. Предложения Яндекс Еды относятся к доставке."
        elif "direct" in channels and self.id == "pyaterochka":
            message = "Прямой розничный каталог X5 выбранных филиалов. Дополнительные каналы цен подписаны отдельно."
        elif 'direct' in channels and 'edadeal' in channels:
            name=getattr(self.direct,'name',self.id)
            message=f'Прямые цены сети «{name}» и отдельные опубликованные предложения Едадила. Канал указан у каждого товара; полный ассортимент и физические остатки неизвестны.'
        elif self.id == 'dixy' and 'dixy_web_store' in channels:
            message = 'Адресный каталог сайта Дикси: первые поисковые подсказки и продолжение по точным артикулам. Акции Едадила показаны отдельно. Полный ассортимент и кассовые цены не подтверждены.'
        elif "edadeal" in channels:
            name = getattr(self.direct, 'name', self.id)
            message = f"Опубликованные предложения Едадила для выбранных филиалов сети «{name}». Полный ассортимент и остатки неизвестны."
            if "yandex_eda" in channels:
                message += " Доставка Яндекс Еды показана отдельно."
        native = direct_result if isinstance(direct_result, SourceResult) else None
        catalog_price_evidence = native.catalog_price_evidence if native else []
        detail_failure = native.browser_evidence.get("read_failure") if self.id == "pyaterochka" and native else None
        evidence = {
            "direct_status": direct_status, "channel_limited": channel_limited,
            "failure_scope": native.browser_evidence.get("failure_scope") if native else None,
            "pagination": native.browser_evidence.get("pagination", []) if native else [],
            "direct_transport": native.browser_evidence.get("transport") if native else None,
            "sales_channels_received": channels, "branches": branches,
            "channel_results": [
                {"sales_channels": sorted({o.sales_channel for o in r.offers}) or (["direct"] if r is native else []),
                 "status": r.status, "read_method": r.read_method, "offer_count": len(r.offers),
                 "observed_at": r.observed_at, "truncated": r.truncated, "error_code": r.error_code,
                 "branches": r.browser_evidence.get("branches", []), "message": r.message}
                for r in results if isinstance(r, SourceResult)
            ],
            "channel_failures": sum(not isinstance(r, SourceResult) or r.status not in ("ok", "partial") for r in results),
        }
        if detail_failure and detail_failure.get("stage") == "detail":
            evidence["read_failure"] = detail_failure
            message += " Чтение подробных карточек прервано. В выдаче сохранены полученные цены."
        if not offers:
            message = "Товары не получены; по этому ответу нельзя судить об ассортименте магазина."
            read_method = "access_check"
            if native and direct_status not in ("ok", "partial"):
                message = native.message + " " + message
            elif (self.id == "pyaterochka" and native and native.read_method in ("api", "native_browser")
                  and evidence["pagination"]):
                read_method = native.read_method
                message = "Адресная выдача прочитана. Сопоставимых цен в полученных строках нет."
            return SourceResult(source=self.id, status="partial", read_method=read_method,
                truncated=read_method != "access_check" and native.truncated,
                stores=list(stores.values()), message=message, browser_evidence=evidence,
                catalog_price_evidence=catalog_price_evidence, error_code=native.error_code if native else None)
        return SourceResult(source=self.id, status="partial", catalog_price_evidence=catalog_price_evidence,
            read_method='native_browser' if any(r.read_method == 'native_browser' for r in valid) else 'api',
            offers=list(offers.values()),
            stores=list(stores.values()), truncated=any(r.truncated for r in valid),
            observed_at=min((o.observed_at for o in offers.values()), default=now()),
            message=message, error_code=native.error_code if "read_failure" in evidence else None,
            browser_evidence=evidence)


EDA_PROVIDERS = (PyaterochkaEda, PerekrestokEda, VkusvillEda, LentaEda, MetroEda, MonetkaEda)
