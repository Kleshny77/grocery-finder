from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
import httpx
from pathlib import Path
from urllib.parse import urlencode, urlparse, parse_qs

from .budget import BudgetExceeded, current_budget
from .normalize import radius_bounds
from .models import Nutrition, Offer, SearchRequest, SourceResult, Store, now
from .normalize import amount_from_name, assorted_product, clean, convert_amount, distance, finalize_offer, number, nutrition_from_text
from .transport import NeedsLogin, Transport
from .product_intent import commodity_relevance, identifier_query, is_sweet_potato_query
from .product_links import magnit_product_url, live_magnit_url
from .product_media import attach_photo,gallery_urls,image_url
from .globus_availability import storefront_availability
from .globus_prices import has_weight_fields, rubles_per_kg, weight_display, weight_price_details
from .dixy import Dixy
from .lavka_http import LavkaHttp
from .x5 import PyaterochkaScoped
from .perekrestok import Perekrestok
from .background_x5 import BackgroundX5
from .background_ozon import BackgroundOzon
from .bristol import Bristol
from .krasnoe_beloe import KrasnoeBeloe
from .chizhik import ChizhikPromos
from .retail_promotions import AvokadoPromotions, AvoskaPromotions
from .dobryninsky import Dobryninsky
from .coolclever import CoolClever
from .magnolia import Magnolia
from .palych import Palych
from .lenta import Lenta
from .fasol import Fasol
from .ermolino import ErmolinoReference
from .samokat import Samokat
from .metro import Metro
from .auchan import Auchan
from .spar import Spar
from .monetka import Monetka
from .yarche import Yarche, YarcheRetail
from .amwine import Amwine
from .milti import Milti
from .eda import AzbukaEda
from .okey import Okey
from .kuper import KuperAccess
from .vkusvill_auth import VkusvillAuth, VkusvillAuthError
from .vkusvill_retail import POLICY_CANDIDATES as VKUSVILL_POLICY_CANDIDATES
from .vkusvill_retail import exact_stock_evidence as vkusvill_exact_stock
from .vkusvill_retail import retail_offers as vkusvill_retail_offers, reviewed_store_location


def store_model(id, name, address, lat, lon, req):
    lat, lon = number(lat), number(lon)
    return Store(id=str(id), name=name, address=clean(address) or None, latitude=lat, longitude=lon,
                 distance_m=distance(req.location.latitude, req.location.longitude, lat, lon) if lat is not None and lon is not None else None)


def items(data, keys=("items", "products", "stores", "data", "results")):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in keys:
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
            if isinstance(data.get(key), dict):
                found = items(data[key], keys)
                if found:
                    return found
    return []


class Provider:
    id = ""
    name = ""
    def __init__(self, transport: Transport):
        self.t = transport


class Vkusvill(Provider):
    id, name = "vkusvill", "ВкусВилл"

    async def call(self, tool, arguments):
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        if tool == "vkusvill_products_search":
            self.catalog_authenticated = False
            runtime = getattr(self.t, "runtime", None)
            if runtime and (runtime / "vkusvill-oauth" / "tokens.json").is_file():
                try:
                    token = await VkusvillAuth(runtime / "vkusvill-oauth").access_token()
                except VkusvillAuthError:
                    raise NeedsLogin("Сессия адресного каталога ВкусВилла истекла. Завершите локальный OAuth-вход; секреты в чат не передавайте.") from None
                headers["Authorization"] = "Bearer " + token
                self.catalog_authenticated = True
        r = await self.t.http.post("https://mcp.vkusvill.ru/mcp", headers=headers,
                                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
        r.raise_for_status()
        text = r.text
        if not text.lstrip().startswith("{"):
            text = next(line[5:].strip() for line in text.splitlines() if line.startswith("data:"))
        result = json.loads(text)
        if "error" in result:
            raise RuntimeError(str(result["error"]))
        result = result["result"]
        if result.get("isError"):
            raise RuntimeError("Ошибка инструмента ВкусВилл")
        payload = result.get("structuredContent")
        if payload is None:
            payload = json.loads("".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"))
        if not payload.get("ok", True):
            raise RuntimeError(str(payload.get("error", "Ошибка ВкусВилл")))
        return payload.get("data", payload)

    async def local_stores(self, req):
        # Read the retailer's complete public locator, not a few metro pages.
        response = await self.t.http.get("https://vkusvill.ru/shops/")
        response.raise_for_status()
        match = re.search(r"shopListItems\s*=\s*", response.text)
        if not match:
            raise ValueError("ВкусВилл: официальный список магазинов не прочитан")
        rows, _ = json.JSONDecoder().raw_decode(response.text[match.end():])
        if not isinstance(rows, dict):
            raise ValueError("ВкусВилл: неверный формат списка магазинов")
        stores = []
        for row in rows.values():
            if row.get("WILL_OPEN") or "даркстор" in clean(row.get("ADDRESS", "")).lower() or not row.get("LAT") or not row.get("LON"):
                continue
            store = store_model(row["ID"], self.name,
                clean(row.get("CITY", "") + ", " + row.get("ADDRESS", "")),
                number(row["LAT"]), number(row["LON"]), req)
            store = reviewed_store_location(store, req)
            if store.distance_m is not None and store.distance_m <= req.location.radius_m:
                stores.append(store)
        return sorted(stores, key=lambda store: store.distance_m)

    @staticmethod
    def parse(p):
        prices = p.get("price") or {}
        price = number(prices.get("current"))
        sku = str(p.get("id") or "")
        name = clean(p.get("name"))
        basis = {"": "package", "шт": "package", "кг": "kg", "л": "liter"}.get(clean(p.get("unit")).lower().rstrip("."))
        if (not price or price <= 0 or prices.get("currency") not in (None, "RUB")
                or not sku.isascii() or not sku.isdigit() or not name or basis is None):
            return None
        weight = p.get("weight") or {}
        amount, unit = convert_amount(weight.get("value"), weight.get("unit", ""))
        nutrition_labels = {}
        ingredients = []
        for prop in p.get("properties") or []:
            if not isinstance(prop, dict):
                continue
            label, value = clean(prop.get("name")).lower(), clean(prop.get("value"))
            if not value:
                continue
            if label in {"состав", "состав продукта"}:
                ingredients.append(value)
            if "ценност" in label or "клетчат" in label:
                text = f"{label}: {value}"
                parsed_basis = nutrition_from_text(text).basis
                if parsed_basis != "unknown":
                    nutrition_labels.setdefault(parsed_basis, []).append(text)
        preferred_basis = {"kg": "100g", "liter": "100ml"}.get(basis) or {"g": "100g", "ml": "100ml"}.get(unit)
        labels = (next(iter(nutrition_labels.values())) if len(nutrition_labels) == 1
                  else nutrition_labels.get(preferred_basis, []))
        nutrition = nutrition_from_text(" ".join(labels))
        categories = [{"id": str(row["id"]), "name": clean(row.get("name"))}
                      for row in p.get("category") or [] if isinstance(row, dict) and row.get("id")]
        brand = clean(p["brand"]) if isinstance(p.get("brand"), str) else None
        stamp = now()
        return finalize_offer(Offer(
            id=sku, catalog_product_id=sku, source="vkusvill", name=name, url=p.get("url"),
            brand=brand or None, price_rub=price, regular_price_rub=number(prices.get("old")),
            amount=amount, amount_unit=unit, price_basis=basis, nutrition=nutrition,
            ingredients=" ".join(dict.fromkeys(ingredients)) or None,
            ingredients_observed_at=stamp if ingredients else None, observed_at=stamp,
            evidence_urls=["https://mcp.vkusvill.ru/mcp"],
            metrics={"catalog_read": {"category_path": categories}} if categories else {},
        ))

    async def search(self, req):
        identifier = identifier_query(req.query)
        sku = identifier[1] if identifier and identifier[0] != "gtin" else None
        reported_totals = set()
        category_filters = {}
        truncated = False
        card_url = None
        if sku:
            data = await self.call("vkusvill_product_details", {"id": int(sku)})
            if str(data.get("id")) != sku:
                return SourceResult(source=self.id, status="partial", read_method="access_check", error_code="sku_context",
                                    message="Карточка ВкусВилла не подтвердила запрошенный артикул.")
            found = [data]
            card_url = data.get("url")
        else:
            found = []
            for page in range(1, math.ceil(req.per_source_limit / 10) + 1):
                data = await self.call("vkusvill_products_search", {"q": req.query, "page": page, "limit": 10, "mode": "full", "sort": "price_asc", "vvonly": 0})
                found.extend(data.get("items", []))
                meta = data.get("meta") or {}
                total = meta.get("total")
                if type(total) is int and total >= 0:
                    reported_totals.add(total)
                for facet in (data.get("facets") or {}).get("categories") or []:
                    facet_id = facet.get("category_id") if isinstance(facet, dict) else None
                    if type(facet_id) is int and facet_id > 0:
                        category_filters[facet_id] = clean(facet.get("category_name"))
                truncated = meta.get("has_more", False)
                if not truncated:
                    break
        authenticated = sku is None and getattr(self, "catalog_authenticated", False)
        try:
            stores = await self.local_stores(req)
            locator_error = False
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            stores = []
            locator_error = True
        nearest = stores[0] if stores else None
        offers = []
        for p in found:
            o = self.parse(p)
            if not o:
                continue
            if authenticated:
                o.fulfillment = "delivery_candidate"
                o.warnings.append("Каталог получен с личной авторизацией. Адрес в аккаунте ещё не сверён с домом; остаток физического магазина не подтверждён.")
            elif sku:
                o.warnings.append("Общая цена каталога ВкусВилл. Для цены филиала нужен отдельный источник.")
            elif nearest and nearest.distance_m <= req.location.radius_m:
                o.store, o.fulfillment = nearest, "pickup"
                o.warnings.append("Рядом есть магазин ВкусВилл, но официальный MCP не позволяет выбрать физическую точку и подтвердить её цену и остаток.")
            else:
                o.fulfillment = "delivery_candidate"
                o.warnings.append("Наличие и доставка по адресу не проверены: нужна авторизация ВкусВилл.")
            if o.nutrition.ranges:
                o.warnings.append("КБЖУ различается у производителей: для оценки взяты больше калорий и меньше белка/клетчатки.")
            offers.append(o)
        message = "Личный каталог доставки; выбранный в аккаунте дом ещё не сверён с запросом. Наличие физической точки не проверяется." if authenticated else "Общий каталог. OAuth нужен для ассортимента доставки по адресу аккаунта; наличие в физическом магазине через MCP не проверяется."
        if locator_error:
            message += " Официальный справочник магазинов не ответил."
        search_window = {"scope": "exact_sku" if sku else "search_results",
                         "source_reported_count": next(iter(reported_totals)) if len(reported_totals) == 1 else None,
                         "rows_received": len(found), "unique_priced_skus": len({o.catalog_product_id for o in offers}),
                         "category_filters": [{"id": key, "name": label} for key, label in category_filters.items()]}
        evidence = {}
        if not authenticated:
            retail = []
            try:
                retail, evidence = await vkusvill_retail_offers(self.t.http, req, offers, stores)
                if retail:
                    qualified = {o.id for o in retail}
                    offers = retail + [o for o in offers if o.id not in qualified]
                    message += (f" Для {len(qualified)} точных товаров «Базовой корзины» применено официальное правило "
                        "равных московских цен; формат магазина и его текущий остаток проверены отдельно. "
                        "Остальные товары остаются без подтверждённой цены физического магазина.")
            except BudgetExceeded:
                evidence = {'scope': 'uniform_price_policy_subset', 'state': 'request_budget'}
            except (httpx.HTTPError, ValueError, KeyError, TypeError, RuntimeError):
                evidence = {'scope': 'uniform_price_policy_subset', 'state': 'not_verified'}
            if sku and sku not in VKUSVILL_POLICY_CANDIDATES and stores:
                stock = await vkusvill_exact_stock(self.t.http, req, sku, card_url, stores)
                evidence['public_stock'] = stock
                if stock['confirmed_store_count']:
                    message += " Карта сети отдельно подтвердила остаток по артикулу; цена в этих филиалах неизвестна."
        return SourceResult(source=self.id, status="partial", offers=offers, stores=stores,
                            truncated=truncated, message=message,
                            browser_evidence={**evidence, "search_window": search_window})



def extract_nutrition(data) -> Nutrition:
    """Read labelled attributes only. A random number elsewhere in JSON is not nutrition."""
    chunks = []
    def visit(value):
        if isinstance(value, dict):
            label = clean(value.get("name") or value.get("title") or value.get("key") or "")
            v = value.get("value")
            if re.search(r"100\s*(?:г|гр|g|мл|ml)", label, re.I):
                chunks.append(label)
            if label and v is not None and re.search(r"белк|жир|углевод|клетчат|волокн|энергет|калор|ценност|ккал", label, re.I):
                text = "0" if type(v) in (int, float) and v == 0 else clean(v)
                if re.fullmatch(r"ккал", label, re.I):
                    chunks.append(text + " ккал")
                    continue_children = False
                else:
                    continue_children = True
                if re.search(r"энергет|калор", label, re.I) and "ккал" not in text.lower() and "кдж" not in text.lower():
                    # Unlabelled energy units cannot safely be treated as kcal.
                    chunks.append(label + ": " + text)
                elif continue_children:
                    chunks.append(label + ": " + text)
            for k, v in value.items():
                if k in ("nutrition", "nutritionalValue", "nutritionalValues", "nutrients") and isinstance(v, str):
                    chunks.append(v)
                elif isinstance(v, (dict, list)):
                    visit(v)
        elif isinstance(value, list):
            for x in value:
                visit(x)
    visit(data)
    return nutrition_from_text(" ".join(chunks))


# A bundle's advertised average is not a payable single-pack price.
_MAGNIT_MULTIBUY = re.compile(
    r'(?<![\d.,])\b[1-9]\d*\s*\+\s*[1-9]\d*\b(?!\s*%)'
    r'|\b(?:от|при покупке)\s+(?:[2-9]|[1-9]\d+)\s*(?:шт|упаков|банок|товар|бутыл)'
    r'|\b(?:два|две|три|четыре|пять|[2-9]\d*)\s+(?:товара|товаров|упаковки|штуки)\s+по цене',
    re.IGNORECASE,
)


def magnit_multibuy_badge(data):
    for badge in data.get('badges') or []:
        if not isinstance(badge, dict):
            continue
        for field in ('text', 'description', 'markdownDescription'):
            label = clean(badge.get(field))
            if _MAGNIT_MULTIBUY.search(label):
                return clean(badge.get('text')) or label
    return None


def magnit_stock(data):
    quantity = number(data.get('quantity'))
    if quantity is not None and (not math.isfinite(quantity) or quantity < 0):
        quantity = None
    if data.get('isMissing') is True:
        return None, 'unavailable'
    if quantity is None:
        return None, 'unknown'
    return quantity, 'confirmed' if quantity > 0 else 'unavailable'


def magnit_weighted_price(data):
    """Normalize a declared sale step to rubles per kg or litre."""
    weighted = data.get('weighted') or {}
    if weighted.get('isWeighted') is not True:
        return None
    amount, unit = amount_from_name(str(weighted.get('unitLabel') or ''))
    step_price = number(weighted.get('unitPrice'))
    if not amount or unit not in ('g', 'ml') or not step_price or step_price <= 0:
        return None
    return ('kg' if unit == 'g' else 'liter', step_price * 10 / amount)


def magnit_price_expiry(data):
    promotion = data.get('promotion') or {}
    price, old = number(data.get('price')), number(promotion.get('oldPrice'))
    if (promotion.get('isPromotion') is not False and price and old and 0 < price < old
            and not magnit_multibuy_badge(data)):
        return promotion.get('endDate')
    return None


def magnit_regular_price(data):
    """Return the comparable pre-sale package price in rubles for a current promotion."""
    from datetime import datetime, timezone
    promotion = data.get('promotion') or {}
    if promotion.get('isPromotion') is False or magnit_multibuy_badge(data):
        return None
    price, old = number(data.get('price')), number(promotion.get('oldPrice'))
    if not price or not old or not 0 < price < old:
        return None
    try:
        current = datetime.now(timezone.utc)
        start, end = promotion.get('startDate'), promotion.get('endDate')
        if start and datetime.fromisoformat(start.replace('Z', '+00:00')) > current:
            return None
        if end and datetime.fromisoformat(end.replace('Z', '+00:00')) < current:
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    return old / 100


def magnit_brand(data):
    for section in data.get('details') or []:
        if section.get('type') != 'tableType':
            continue
        for item in section.get('parameters') or []:
            if clean(item.get('name')).casefold() == 'бренд':
                return clean(item.get('value')) or None
    return None


def magnit_various_manufacturers(data):
    details = data.get('details')
    if not isinstance(details, list):
        return False
    for section in details:
        if not isinstance(section, dict):
            continue
        if (section.get('type') == 'stringType'
                and clean(section.get('name')).casefold() == 'дополнительная информация'
                and 'поставляют разные производители' in clean(section.get('value')).casefold()):
            return True
        parameters = section.get('parameters')
        if section.get('type') == 'tableType' and isinstance(parameters, list):
            if any(isinstance(p, dict) and clean(p.get('name')).casefold() == 'бренд'
                   and clean(p.get('value')).casefold() == 'различные бренды' for p in parameters):
                return True
    return False


def magnit_energy_conflicts(nutrition: Nutrition) -> bool:
    if nutrition.basis not in {'100g', '100ml'} or nutrition.kcal is None:
        return False
    # Use protein and fat alone, with room for rounding on the published label.
    minimum_energy = 4 * (nutrition.protein or 0) + 9 * (nutrition.fat or 0)
    return nutrition.kcal + 10 < minimum_energy


def set_magnit_nutrition(offer, data, *, manufacturer_varies=None):
    if manufacturer_varies is None:
        manufacturer_varies = magnit_various_manufacturers(data)
    if manufacturer_varies or offer.metrics.get('manufacturer_varies') is True:
        offer.nutrition = Nutrition()
        if not offer.metrics.get('manufacturer_varies'):
            offer.warnings.append('У товара могут быть разные производители. КБЖУ зависит от упаковки.')
        offer.metrics['manufacturer_varies'] = True
    else:
        offer.nutrition = extract_nutrition(data)
        if magnit_energy_conflicts(offer.nutrition):
            offer.nutrition = Nutrition()
            offer.warnings.append('В карточке Магнита противоречат друг другу калорийность и БЖУ.')


class Magnit(Provider):
    id, name = "magnit", "Магнит"
    browser_fallback = True
    # Magnit's current site maps physical store formats to these OFFLINE types.
    # catalogType=1 is in-store; express/catalogType=3 is online pickup.
    OFFLINE_TYPES = {"MM": "1", "MM_MINI": "13", "GM": "2", "ME": "6",
                     "DG": "3", "MO": "5", "MC": "9", "ZARYAD": "16", "V1": "8"}
    FORMAT_NAMES = {"DG": "М.Косметик", "MO": "Магнит Опт", "MC": "Моя цена",
                    "ZARYAD": "Заряд от Магнита", "V1": "В1 · группа Магнит"}

    @staticmethod
    def price_disputes():
        # Explicit user reports stay quarantined until independently resolved.
        # A new fetch or the passage of time does not resolve a price conflict.
        local = Path(__file__).resolve().parents[1] / '.runtime' / 'price-disputes.json'
        path = local if local.is_file() else Path(__file__).with_name('price-disputes.json')
        rows = json.loads(path.read_text())
        return {(r["store_id"], r["product_id"]): r for r in rows
                if r["source"] == "magnit" and r["status"] == "unresolved"}

    async def post(self, path, body):
        return await self.t.json("https://magnit.ru" + path, method="POST", json=body, source=self.id, browser_fallback=self.browser_fallback,
                                 headers={"Origin": "https://magnit.ru", "Referer": "https://magnit.ru/"})

    async def store_payload(self, req):
        north, south, west, east = radius_bounds(req.location.latitude,
            req.location.longitude, req.location.radius_m)
        all_rows, seen = [], set()
        for offset in range(0, 500, 100):
            data = await self.post("/webgate/v1/stores-facade/search/detail", {
                "filters": {"geo": {"typeName": "box",
                    "leftTopPoint": {"latitude": north, "longitude": west},
                    "rightBottomPoint": {"latitude": south, "longitude": east}},
                    "storeTypeListV2": list(self.OFFLINE_TYPES)},
                "pagination": {"offset": offset, "size": 100}})
            page = items(data)
            pagination = data.get("pagination", {}) if isinstance(data, dict) else {}
            total = number(pagination.get("totalCount") or pagination.get("total") or data.get("totalCount"))
            fingerprint = json.dumps(page, sort_keys=True)
            if fingerprint in seen:
                return all_rows, True
            seen.add(fingerprint)
            all_rows.extend(page)
            if len(page) < 100:
                return all_rows, total is not None and total > len(all_rows)
            if total is not None and len(all_rows) >= total:
                return all_rows, False
        return all_rows, True

    async def search(self, req):
        from .models import now
        raw_stores, store_search_truncated = await self.store_payload(req)
        stores_by_code = {}
        store_types = {}
        for s in raw_stores:
            code = (s.get("externalId") or {}).get("storeCode")
            pos = s.get("coordinates") or {}
            if code:
                model = store_model(code, self.FORMAT_NAMES.get(s.get('storeTypeV2'), self.name), s.get("address"), pos.get("latitude"), pos.get("longitude"), req)
                from .store_hours import magnit_hours
                model.opening_hours=magnit_hours(s)
                if model.distance_m is not None:
                    stores_by_code[model.id] = model
                    store_types[model.id] = self.OFFLINE_TYPES.get(s.get("storeTypeV2"))
        stores = sorted(stores_by_code.values(), key=lambda s: s.distance_m)
        local = [s for s in stores if s.distance_m <= req.location.radius_m]
        if not local:
            return SourceResult(source=self.id, status="partial", stores=stores[:5], truncated=store_search_truncated,
                                message="Нет найденных магазинов в радиусе. Покрытие адреса доставкой не подтверждено.")

        identifier = identifier_query(req.query)
        if identifier and identifier[0] == 'sku':
            return await self.search_article(identifier[1], local, store_types, store_search_truncated)

        semaphore = asyncio.Semaphore(4)
        errors = []
        unsupported = []
        disputes = self.price_disputes()
        price_conflicts = []
        product_search_truncated = False

        async def read_product(p, store, search_observed_at):
            from .magnit_promotions import magnit_bundle
            store_type = store_types[store.id]
            price = number(p.get("price"))
            product_id = p.get("productId") or p.get("id")
            if not price or price <= 0 or product_id is None:
                return None
            listing_bundle = magnit_multibuy_badge(p)
            product_id = str(product_id)
            stock, availability = magnit_stock(p)
            weighted = bool((p.get("weighted") or {}).get("isWeighted"))
            weighted_quote = magnit_weighted_price(p) if weighted else None
            if weighted and not weighted_quote:
                return None
            price_basis, price_rub = weighted_quote or ('package', price / 100)
            search_context_verified = str(p.get("storeCode", "")) == store.id and str(p.get("catalogType", "1")) == "1"
            detail_url = f"https://magnit.ru/webgate/v2/goods/{product_id}/stores/{store.id}"
            search_url = "https://magnit.ru/webgate/v2/goods/search"
            regular_price = magnit_regular_price(p) if search_context_verified and not weighted else None
            o = Offer(id=product_id, source=self.id, name=clean(p.get("name")), price_rub=price_rub, store=store,
                      sales_channel="magnit_in_store",
                      regular_price_rub=regular_price,
                      price_valid_until=magnit_price_expiry(p) if search_context_verified and not weighted else None,
                      store_context_verified=search_context_verified, observed_at=search_observed_at,
                      evidence_urls=[search_url, detail_url + f"?storetype={store_type}&catalogtype=1"],
                      price_basis=price_basis,
                      stock=stock, availability=availability,
                      stock_observed_at=search_observed_at if availability != "unknown" else None,
                      stock_evidence="magnit_branch_search" if availability != "unknown" else None,
                      requires_loyalty=any("карт" in clean(b.get("text")).lower() for b in p.get("badges", [])), fulfillment="pickup",
                      url=magnit_product_url(product_id, store.id, store_type, p),
                      live_catalog_url=live_magnit_url(product_id, store.id, req, store_type))
            o.warnings.append("Цена каталога «В магазине». Ссылка на карточку может открыть другой выбранный на сайте режим и цену; онлайн-самовывоз — отдельный каталог.")
            attach_photo(o,product_id,o.name,gallery_urls(p),search_observed_at)
            if not search_context_verified:
                o.warnings.append("Поиск вернул товар другого магазина; магазин товара не подтверждён.")
            try:
                async with semaphore:
                    detail = await self.t.json(detail_url, params={"storetype": store_type, "catalogtype": "1"})
                detail_context_verified = str(detail.get("storeCode", "")) == store.id and str(detail.get("id", "")) == product_id
                if detail.get("pageUrl"):
                    context = parse_qs(urlparse(detail["pageUrl"]).query)
                    detail_context_verified &= all(context.get(k) == [v] for k, v in
                                                   {"shopCode": store.id, "shopType": store_type, "catalogType": "1"}.items())
                o.store_context_verified = search_context_verified and detail_context_verified
                if not detail_context_verified:
                    o.warnings.append("Карточка не подтвердила запрошенный магазин и товар; наличие требует проверки.")
                else:
                    # Detail is newer than search. Never let search stock or price
                    # override the current response for this exact store/product.
                    detail_price = number(detail.get("price"))
                    detail_stock, detail_availability = magnit_stock(detail)
                    detail_quote = magnit_weighted_price(detail)
                    if detail_quote and detail_quote[0] == o.price_basis:
                        o.price_rub = detail_quote[1]
                    elif (detail_price and detail_price > 0 and o.price_basis == "package"
                          and not (detail.get("weighted") or {}).get("isWeighted")):
                        o.price_rub = detail_price / 100
                    else:
                        return None
                    o.requires_loyalty = any("карт" in clean(b.get("text")).lower() for b in detail.get("badges", p.get("badges", [])))
                    if listing_bundle or magnit_multibuy_badge(detail):
                        bundle = magnit_bundle(detail)
                        if not o.store_context_verified or not bundle or magnit_bundle(p, verified=bundle[1]) != bundle:
                            return None
                        o.price_rub, o.quantity_promotion = bundle
                        o.requires_loyalty = False
                        o.regular_price_rub = None
                    elif o.price_basis == "package":
                        o.regular_price_rub = magnit_regular_price(detail)
                    o.price_valid_until = magnit_price_expiry(detail) if o.price_basis == "package" and not o.quantity_promotion else None
                    stamp = now()
                    if detail_availability != "unknown":
                        o.stock = detail_stock
                        o.availability = detail_availability
                        o.stock_observed_at = stamp
                        o.stock_evidence = "magnit_branch_detail"
                    o.brand = magnit_brand(detail)
                    set_magnit_nutrition(o, detail, manufacturer_varies=(magnit_various_manufacturers(detail)
                        or search_context_verified and magnit_various_manufacturers(p)))
                    o.url = magnit_product_url(product_id, store.id, store_type, detail)
                    o.observed_at = stamp
                    attach_photo(o,detail.get('id'),clean(detail.get('name')),gallery_urls(detail),o.observed_at)
            except Exception:
                if listing_bundle:
                    return None
                set_magnit_nutrition(o, p)
                o.warnings.append("Подробную карточку получить не удалось; использованы цена и остаток из текущего поиска.")
            if listing_bundle and not o.quantity_promotion:
                return None
            dispute = disputes.get((store.id, product_id))
            if dispute:
                price_conflicts.append({**dispute, "name": o.name, "address": store.address,
                                        "api_price_rub": o.price_rub, "observed_at": o.observed_at,
                                        "sales_channel": o.sales_channel,
                                        "excluded_from_recommendations": True})
                return None
            return finalize_offer(o)

        pending = []
        branch_states = {}
        for store in local:
            if not store_types.get(store.id):
                unsupported.append(store.id)
                branch_states[store.id] = 'unmapped'
                continue
            seen = set()
            successful_sorts = 0
            # Both are native sorts. The displayed package-price order alone
            # cannot guarantee the cheapest RUB/kg, so retain relevance too.
            term = identifier[1] if identifier else clean(req.query)
            sweet_potato = is_sweet_potato_query(term)
            if sweet_potato:
                term = 'батат'
            exact_name_seen = False
            searches = [(term, {"order": "asc", "type": "price"}),
                        (term, {"order": "desc", "type": "popularity"})]
            if sweet_potato:
                searches.append(('сладкий картофель', {"order": "desc", "type": "popularity"}))
            for search_term, sort in searches:
                if search_term != term and exact_name_seen:
                    break
                try:
                    data = await self.post("/webgate/v2/goods/search", {"term": search_term, "pagination": {"limit": req.per_source_limit, "offset": 0}, "sort": sort, "includeAdultGoods": False, "storeCode": store.id, "storeType": store_types[store.id], "catalogType": "1"})
                except Exception:
                    errors.append(store.id)
                    continue
                successful_sorts += 1
                search_observed_at = now()
                products = data.get("items", [])
                product_total = number((data.get("pagination") or {}).get("totalCount"))
                product_search_truncated |= len(products) >= req.per_source_limit or (product_total is not None and product_total > len(products))
                for product in products:
                    if sweet_potato and commodity_relevance(clean(product.get('name')).lower().replace('ё','е'), term):
                        exact_name_seen = True
                    ident = str(product.get("productId") or product.get("id"))
                    if ident not in seen:
                        seen.add(ident)
                        pending.append((product, store, search_observed_at))
            if not successful_sorts:
                branch_states[store.id] = 'unavailable'
                continue
            branch_states[store.id] = 'prices_hidden' if seen else 'no_matches'
        offers = [o for o in await asyncio.gather(*(read_product(*args) for args in pending)) if o is not None]
        for offer in offers:
            if offer.store_context_verified:
                branch_states[offer.store.id] = 'offers'
        messages = ["Каталог Магнита «В магазине», не онлайн-самовывоз. Использованы нативные выдачи по цене упаковки и популярности; цена за кг/л рассчитывается отдельно. Выборка ограничена."]
        if price_conflicts:
            messages.append(f"Исключено предложений с неразрешённым расхождением цены сайта и API: {len(price_conflicts)}. Повторное чтение API само по себе не подтверждает эти цены.")
        if unsupported:
            messages.append(f"Формат каталога не подтверждён для {len(unsupported)} магазинов; их цены не подставлены из другого формата.")
        if errors:
            messages.append(f"Часть поисковых запросов не ответила в {len(set(errors))} из {len(local)} найденных магазинов в радиусе.")
        if store_search_truncated:
            messages.append("Список магазинов ограничен ответом карты; охват всех магазинов не подтверждён.")
        return SourceResult(source=self.id, status="partial" if errors or unsupported or price_conflicts or store_search_truncated else "ok", offers=offers,
                            price_conflicts=price_conflicts,
                            browser_evidence={'branches': [{'store_id': s.id, 'state': branch_states.get(s.id, 'unavailable'),
                                'sales_channel':'magnit_in_store','store_type': store_types.get(s.id),
                                'address': s.address} for s in local]},
                            stores=local, truncated=store_search_truncated or product_search_truncated, message=" ".join(messages))


    async def search_article(self, sku, stores, store_types, map_truncated):
        from .live_product import parse_branch

        branches, offers = [], []
        disputes = self.price_disputes()
        for store in stores:
            store_type = store_types.get(store.id)
            state = 'unmapped'
            if (store.id, sku) in disputes:
                state = 'price_conflict'
            elif store_type:
                endpoint = f"https://magnit.ru/webgate/v2/goods/{sku}/stores/{store.id}"
                try:
                    data = await self.t.json(endpoint, params={'storetype':store_type, 'catalogtype':'1'})
                    row = parse_branch(data, sku, store, store_type)
                    state = row['status']
                    if state == 'unavailable':
                        state = 'catalog_reports_unavailable'
                    if row['offer']:
                        offers.append(Offer.model_validate(row['offer']))
                        state = 'offers'
                except httpx.HTTPStatusError as exc:
                    state = 'product_page_missing' if exc.response.status_code == 404 else 'request_failed'
                except Exception:
                    state = 'request_failed'
            branches.append({'store_id':store.id, 'address':store.address, 'state':state,
                             'sales_channel':'magnit_in_store'})
        incomplete = any(row['state'] not in {'offers', 'catalog_reports_unavailable'} for row in branches)
        return SourceResult(source=self.id, status='partial' if incomplete or map_truncated else 'ok',
            stores=stores, offers=offers, truncated=map_truncated, browser_evidence={'branches':branches},
            message='Проверены карточки точного артикула в выбранных филиалах.')


class Globus(Provider):
    id, name = "globus", "Глобус"
    base = "https://digitalone.globus.ru/d1-front-bff/api-web/v1/"

    @staticmethod
    def anonymous_address(req):
        # The native form's documented fields. Unsupported/free-form address
        # shapes remain unknown instead of inventing a structured building.
        parts=[clean(p) for p in req.location.address.split(",")]
        if len(parts)!=3:
            return None
        house=re.sub(r"\b(?:корпус|корп)\b\.?","к",parts[2],flags=re.I)
        house=re.sub(r"\b(?:строение|стр)\b\.?","стр",house,flags=re.I)
        house=re.sub(r"\s+","",house)
        if not re.fullmatch(r"\d+[а-яa-z]?(?:(?:к|стр)\d+)?(?:/\d+)?",house,re.I):
            return None
        return {"full_addr":clean(req.location.address),"country":"Россия","location":parts[0],
                "street":parts[1],"house":house,"apartment":"",
                "geo_lat":str(req.location.latitude),"geo_long":str(req.location.longitude)}

    @staticmethod
    def rejected_home(context,zone,req,store_ids):
        from .ranking import normalized_address
        c=(context.get("data") or {}).get("context")
        if not isinstance(c,dict) or c.get("purchase_method")!=2 or c.get("is_default") is not False or c.get("user_uuid") is not None or c.get("im_available") is not False:
            return False
        a=c.get("address")
        if not isinstance(a,dict) or normalized_address(a.get("full_addr"))!=normalized_address(req.location.address):
            return False
        lat,lon=number(a.get("geo_lat")),number(a.get("geo_long"))
        if lat is None or lon is None or distance(req.location.latitude,req.location.longitude,lat,lon)>80 or str(c.get("store_id")) not in store_ids:
            return False
        return any(n.get("code")=="not_delivery_zone" for n in zone.get("notifications",[]) if isinstance(n,dict))

    async def guest_context(self, headers, *, allow_new=False):
        try:
            response = await self.t.json(self.base + "context", headers=headers)
        except httpx.HTTPStatusError as error:
            if allow_new and error.response.status_code == 404:
                return {}
            raise
        context = (response.get("data") or {}).get("context")
        if not isinstance(context, dict) or "user_uuid" not in context:
            raise ValueError("Глобус не подтвердил гостевой контекст")
        if context["user_uuid"] is not None:
            raise PermissionError("Глобус вернул авторизованный контекст")
        return context

    async def check_home_delivery(self,req,headers,store_ids):
        address=self.anonymous_address(req)
        if not address:
            return False
        try:
            await self.t.json(self.base+"context",method="PATCH",headers=headers,
                json={"context":{"purchase_method":2,"is_default":False,"address":address}})
            context=await self.guest_context(headers)
            zone=await self.t.json(self.base+"directories/map-polygons",headers=headers)
            return self.rejected_home({"data":{"context":context}},zone,req,store_ids)
        except (httpx.HTTPError, ValueError, TypeError, BudgetExceeded):
            # An inaccessible checker, a missing address or an accepted input
            # alone cannot establish either delivery availability or rejection.
            return False

    async def confirm_store_context(self, headers, store_id):
        context = await self.guest_context(headers)
        if type(context.get("purchase_method")) is not int or context["purchase_method"] != 1 or str(context.get("store_id")) != store_id:
            raise ValueError("Глобус выбрал другой каталог")

    async def select_store_context(self, headers, store_id):
        # This context belongs to a verified anonymous device only.
        await self.t.json(self.base + "context", method="PATCH", headers=headers,
            json={"context": {"purchase_method": 1, "store_id": int(store_id)}}, follow_redirects=False)
        await self.confirm_store_context(headers, store_id)

    @staticmethod
    def product_image(product):
        preview = product.get("preview_image")
        return image_url("globus", preview.get("url")) if isinstance(preview, dict) else None

    @staticmethod
    def package_display_price(row):
        amount = row.get("price")
        unit = row.get("unit_basket_text")
        display = row.get("price_representation")
        if (row.get("package_type") == "piece" and unit in ("шт", "уп") and row.get("unit_price_text") == f"1 {unit}"
                and all(type(row.get(field)) is int and row[field] == 1 for field in ("basket_min_volume", "basket_step"))
                and type(amount) is int and amount > 0 and type(row.get("order_price")) is int
                and isinstance(display, dict) and type(display.get("main_value")) is int
                and amount == row["order_price"] == display["main_value"]):
            return amount
        return None

    @staticmethod
    def explicit_no_card(display):
        return isinstance(display, dict) and display.get("style") == "special" and display.get("comments") == ["без карты"]

    @classmethod
    def ordinary_display_price(cls, row, displayed):
        if displayed is None:
            return None
        display = row["price_representation"]
        if (display.get("style") in (None, "regular", "special") and row.get("promotions") == []
                and display.get("additional_value") is None
                and display.get("comments") == [] and not display.get("chips_text") and row.get("cost") is None):
            return displayed
        # The storefront places "без карты" under this secondary amount.
        extra = display.get("additional_value")
        if (cls.explicit_no_card(display) and not display.get("chips_text")
                and type(extra) is int and extra > displayed and type(row.get("cost")) is int and row["cost"] == extra):
            return extra
        return None

    def storefront_offer(self, p, store, observed, *, allow_loyalty, fulfillment,
                         source_route="catalog/search:result"):
        price = number(p.get("price"))
        if not price or price <= 0 or p.get("id") is None:
            return None
        weighted = has_weight_fields(p)
        weight = weight_display(p) if weighted else None
        if weighted and weight is None:
            # The product rate is unknown when the seller's weight and price fields conflict.
            return None
        displayed, grams = weight if weight else (self.package_display_price(p), None)
        display = p.get("price_representation")
        has_card_offer = self.explicit_no_card(display)
        ordinary = self.ordinary_display_price(p, displayed)
        loyalty = has_card_offer and allow_loyalty
        if has_card_offer:
            if ordinary is None:
                return None
            if not loyalty:
                price = ordinary
        reference = isinstance(display, dict) and ordinary is None
        name = clean(" ".join(filter(None, [p.get("name_optional"), p.get("name_required")]))) or clean(p.get("name"))
        price_rub = rubles_per_kg(price, grams) if weighted else price / 100
        regular_rub = (rubles_per_kg(ordinary, grams) if weighted else ordinary / 100) if loyalty else None
        o = Offer(id=str(p["id"]), catalog_product_id=str(p["id"]), source=self.id, name=name, price_rub=price_rub, store=store,
                  store_context_verified=True, price_context_method="globus_guest_store_readback",
                  requires_loyalty=loyalty, price_condition="По карте" if loyalty else "Без карты" if has_card_offer else None,
                  price_is_reference_only=reference,
                  regular_price_rub=regular_rub,
                  observed_at=observed, evidence_urls=[self.base + "directories/stores", self.base + "context",
                                                       self.base + source_route],
                  price_basis="kg" if weighted else "package",
                  fulfillment=fulfillment,
                  url="https://www.globus.ru" + p["url"] if (p.get("url") or "").startswith("/") else p.get("url"))
        if status := storefront_availability(p, sku=o.catalog_product_id, store_id=store.id, stamp=observed):
            o.metrics["catalog_availability"] = status
        if weighted:
            o.metrics["weight_price"] = weight_price_details(p, displayed, grams, price)
        if assorted_product(name):
            o.warnings.append("Витрина не уточнила конкретный вариант товара.")
        else:
            o.nutrition = extract_nutrition(p)
            if url := self.product_image(p):
                attach_photo(o, o.catalog_product_id, o.name, [url], observed)
        if reference:
            o.warnings.append("Витрина не подтвердила обычную цену и условия покупки.")
        return finalize_offer(o)

    async def read_store(self, req, headers, store, rejected):
        await self.select_store_context(headers, store.id)
        d = await self.t.json(self.base + "catalog/search:result", method="POST", headers=headers, json={"query": req.query, "sort": "price_asc", "include": ["products"], "pagination": {"per_page": req.per_source_limit, "page": 1}})
        observed = now()
        await self.confirm_store_context(headers, store.id)
        products = (d.get("data") or {}).get("products") or {}
        rows = products.get("items")
        if d.get("errors") or not isinstance(rows, list):
            raise ValueError("Глобус не вернул страницу товаров")
        page = products.get("pagination") or {}
        if page.get("page") not in (None, 1) or page.get("per_page") not in (None, req.per_source_limit):
            raise ValueError("Ответ Глобуса относится к другой странице")
        near = store.distance_m <= req.location.radius_m
        offers = []
        seen = set()
        for p in rows:
            if not isinstance(p, dict) or str(p.get("id")) in seen:
                continue
            o = self.storefront_offer(p, store, observed, allow_loyalty=req.allow_loyalty,
                                      fulfillment="pickup" if near else "catalog")
            if o is None:
                continue
            seen.add(o.id)
            if not near:
                o.warnings.append("Магазин за пределами радиуса. Собственная доставка Глобуса на дом недоступна по ответу сервиса." if rejected else "Магазин за пределами радиуса. Доставка по адресу не подтверждена.")
            offers.append(o)
        return offers, {"search_rows":len(rows), "search_total":page.get("total"), "search_pages":1,
                        "verified_store_id":store.id, "observed_at":observed}

    async def read_directory(self, req, headers):
        d = await self.t.json(self.base + "directories/stores", headers=headers, follow_redirects=False)
        raw = (d.get("data") or {}).get("stores", [])
        stores = [store_model(s["id"], s.get("name", self.name), s.get("full_addr"),
            (s.get("location") or {}).get("latitude"), (s.get("location") or {}).get("longitude"), req) for s in raw]
        stores = sorted((s for s in stores if s.distance_m is not None and s.id.isdigit()), key=lambda s:s.distance_m)
        if not stores:
            raise ValueError("Не удалось получить координаты магазинов Глобус")
        return stores

    async def search(self, req):
        headers = {"X-App-Id": str(uuid.uuid4())}
        stores = await self.read_directory(req, headers)
        try:
            await self.guest_context(headers, allow_new=True)
            budget = current_budget.get()
            rejected = (not budget or budget.remaining() >= 7) and await self.check_home_delivery(
                req, headers, {s.id for s in stores})
        except (PermissionError, ValueError):
            return SourceResult(source=self.id, status="error", read_method="access_check", error_code="guest_context_unverified",
                                message="Глобус не подтвердил гостевой контекст. Цены не получены.")

        nearby = [s for s in stores if s.distance_m <= req.location.radius_m]
        targets = nearby or [next((s for s in stores if "лавка" not in s.name.lower()), stores[0])]
        offers, branches = [], []
        stop_reason = None
        for store in targets:
            branch = {"store_id":store.id, "address":store.address, "distance_m":store.distance_m,
                      "format":"globus_lavka" if "лавка" in store.name.lower() else "hypermarket"}
            branches.append(branch)
            if not stop_reason and budget and budget.remaining() < 4:
                stop_reason = "request_budget"
            if stop_reason:
                branch.update(state="not_checked", reason=stop_reason)
                continue
            try:
                found, evidence = await self.read_store(req, headers, store, rejected)
                offers.extend(found)
                branch.update(evidence, state="offers" if found else "no_matches")
            except BudgetExceeded:
                stop_reason = "request_budget"
                branch.update(state="not_checked", reason=stop_reason)
            except (PermissionError, ValueError, TypeError, httpx.HTTPError):
                # All targets in this job share one guest context. A failed
                # readback must stop further selection in this session.
                stop_reason = "store_catalog_unverified"
                branch.update(state="unavailable", reason=stop_reason)
        read_count = sum("verified_store_id" in branch for branch in branches)
        note = ("Собственный сервис Глобуса сообщил: «Адрес не входит в зону доставки». "
                if rejected else "Наличие доставки по домашнему адресу не подтверждено. ")
        return SourceResult(source=self.id, status="partial" if read_count or stop_reason == "request_budget" else "error",
                            read_method="api" if read_count else "access_check", error_code=stop_reason,
                            offers=offers, stores=nearby or stores[:4], truncated=True,
                            message=note + f"Подтверждена первая страница для {read_count} из {len(targets)} выбранных магазинов.",
                            browser_evidence={"locator_count":len(stores), "nearby_count":len(nearby),
                                              "branches":branches, "stop_reason":stop_reason})


class Winelab(Provider):
    id, name = "winelab", "ВинЛаб"
    async def search(self, req):
        from .winelab import WinelabNative
        return await WinelabNative().search(req)


class FixPrice(Provider):
    id, name = "fixprice", "Fix Price"

    async def search(self, req):
        from .fixprice import FixPriceNative
        return await FixPriceNative().search(req)



PROVIDERS = [Fasol, ErmolinoReference, Palych, AvokadoPromotions, AvoskaPromotions, Dobryninsky, Magnolia, CoolClever, Vkusvill, Lenta, BackgroundX5, Magnit, Globus, Winelab, FixPrice, LavkaHttp, Dixy,
             Spar, Perekrestok, ChizhikPromos, BackgroundOzon, Yarche, YarcheRetail, Monetka, Auchan, Metro, Okey, Samokat, KuperAccess, Amwine, Milti, AzbukaEda, Bristol, KrasnoeBeloe]

# These fields describe capability, not current access. Live readiness is derived
# from each actual search, verified fulfillment context and returned products.
SOURCE_CATALOG = [
    {"id": "avoska", "name": "Авоська", "implemented": True, "catalog_implemented": True, "access_mode": "api", "kind": "edadeal_promotions", "sales_channel": "edadeal", "reason": "Опубликованные предложения Едадила для трёх привязанных филиалов. Остальные найденные точки видны как непривязанные. Полный ассортимент и остатки неизвестны."},
    {"id": "dobryninsky", "name": "Добрынинский", "implemented": True, "catalog_implemented": True, "access_mode": "api", "kind": "multi_channel_api", "sales_channel": "multiple", "sales_channels": ["dobryninsky_online_pickup", "edadeal"], "reason": "Прямой интернет-каталог выбранного филиала для самовывоза и отдельные акции Едадила. ID филиала, адрес и координаты проверяются на каждой странице. Полный ассортимент, кассовая цена и остатки неизвестны."},
    {"id": "u_palycha", "name": "У Палыча", "implemented": True, "catalog_implemented": True, "access_mode": "api", "kind": "native_http", "sales_channel": "palych_pickup_preorder", "reason": "Цена предзаказа учитывается при подтверждении выбранного филиала до и после чтения. Если селектор пуст, до двух публичных карточек проверяются на опубликованное наличие по адресам без цены или количества. Цена полки и КБЖУ неизвестны."},
    {"id": "fasol", "name": "Фасоль", "implemented": True, "catalog_implemented": True, "access_mode": "api", "sales_channel": "fasol_promotions", "reason": "Официальный каталог акций Фасоли для магазинов из её собственного списка: в радиусе дома подтверждён Измайловский б-р 3А. При каждом поиске проверяется привязка точки к ценовому региону и срок акции. Это не каталог METRO; полный ассортимент и цены остальных точек карты неизвестны."},
    {"id": "okolo", "name": "Около", "implemented": False, "catalog_implemented": False, "access_mode": "unconfigured", "reason": "В Едадиле найдена сеть, но текущий каталог пуст и филиал не привязан. OKOLO.Market — оптовая площадка для бизнеса, её цены не заменяют розничные. Точка карты остаётся без проверенного каталога."},
    {"id": "avokado", "name": "Авокадо", "implemented": True, "catalog_implemented": True, "access_mode": "api", "kind": "edadeal_promotions", "sales_channel": "edadeal", "reason": "Акции Едадила для трёх адресных каталогов в радиусе дома: Монтажная 9с1, Советская 80с10, Борисовская 18. При каждом поиске сверяются сеть, адрес и фильтр филиала. Полный ассортимент и физический остаток неизвестны; непривязанные точки остаются видимыми."},
    {"id": "magnolia", "name": "Магнолия", "kind": "native_http", "implemented": True, "catalog_implemented": True, "access_mode": "api", "reason": "Прямой каталог самовывоза конкретного филиала. Свежий список точек, серверный выбор ценового региона, проверка магазина на каждой странице. До четырёх страниц на филиал; КБЖУ неизвестны."},
    {"id": "coolclever", "name": "КуулКлевер / Мясновъ", "kind": "native_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "reason": "Прямой каталог самовывоза каждого филиала в радиусе. Отдельная анонимная сессия, проверка выбранного адреса до и после чтения. Весовые и условные цены пока исключены."},
    {"id": "krasnoe_beloe", "name": "Красное & Белое", "kind": "native_api", "implemented": True, "catalog_implemented": True, "access_mode": "http_api", "background_web_supported": False, "reason": "Прямой мобильный HTTP API без браузера. Поиск кандидатов по Москве, затем числовые цены каждой точки в выбранном радиусе с проверкой номера, адреса и координат. До двух страниц поиска и 24 товаров. Товары без раскрытой цены отмечены отдельно; средние цены не используются. КБЖУ пока неизвестны.", "browser_url": "https://krasnoeibeloe.ru/"},
    {"id": "yarche", "name": "Ярче! — розничные магазины", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "background_web_supported": False, "reason": "Прямые каталоги акций ближайших филиалов; стандартные страницы по 24 товара. При недоступности сайта используются семь отдельных адресных каталогов Едадила в пределах 3 км от дома. Канал цены указан у каждого предложения. Полный ассортимент, КБЖУ и остатки неизвестны.", "browser_url": "https://xn--80akiai2b0bl4e.xn--p1ai/"},
    {"id": "bristol", "name": "Бристоль", "kind": "native_api", "implemented": True, "catalog_implemented": True, "access_mode": "headless_api", "background_web_supported": False, "reason": "Автономный API через процесс без окон. Филиалы Щёлковское 4 и Тагильская 4В подтверждены официальной картой; скрытые цены и цены «до» исключаются.", "browser_url": "https://bristol.ru/"},
    {"id": "azbuka", "name": "Азбука вкуса", "kind": "yandex_eda_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "sales_channel": "yandex_eda", "background_web_supported": False, "reason": "HTTP-каталог Яндекс Еды для координат дома; выбранный филиал повторно проверяется. Это цены канала доставки. Прямой av.ru блокирует соединение; цены полки не подтверждены.", "browser_url": "https://av.ru/"},
    {"id": "milti", "name": "Милти", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "background_web_supported": False, "reason": "Прямой HTTP-каталог выбранного дома с ценами, скидками, весом и КБЖУ. Адрес проверяется в сохранённом ответе сайта. Цены физической точки Амурская 1А к2 отдельно не подтверждены.", "browser_url": "https://www.mealty.ru/"},
    {"id": "ermolino", "name": "Ермолино", "kind": "brand_reference", "implemented": True, "catalog_implemented": False, "access_mode": "api", "background_web_supported": False, "reason": "Прямой справочник товаров и КБЖУ производителя, до шести карточек на поиск; официальный список магазинов. Цены и ассортимент отдельных филиалов не опубликованы в прочитанных данных. Карточки без цены показаны отдельно и не участвуют в сравнении цен.", "browser_url": "https://www.ermolino-produkty.ru/"},
    {"id": "buhanka", "name": "Буханка", "kind": "unconfigured", "implemented": False, "catalog_implemented": False, "access_mode": "unconfigured", "background_web_supported": False, "reason": "В официальном приложении найден прямой API каталога api.buhanka.ru/api/catalog. Анонимный запрос возвращает 401 Unauthorized. Рабочая авторизация и цены конкретных пекарен пока не подтверждены.", "browser_url": "https://buhanka.ru/"},
    {"id": "local_shops", "name": "Другие небольшие магазины", "kind": "unconfigured", "implemented": False, "catalog_implemented": False, "access_mode": "unconfigured", "background_web_supported": False, "reason": "Найдены на карте: Йола-маркет, Stop Express, мясные и продуктовые магазины. Это кандидаты на проверку; ассортимент и цены не подключены."},
    {"id": "amwine", "name": "Ароматный мир", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "reason": "Цена из официальной карточки выбранного филиала. Первый поиск читает до шести карточек на точку, оставшиеся подсказки сохраняются в очереди."},
    {"id": "vkusvill", "name": "ВкусВилл", "kind": "official_mcp", "implemented": True, "catalog_implemented": True, "access_mode": "api", "browser_assist": False, "login_supported": True, "reason": "Официальный MCP даёт общий каталог. Для точных товаров, прямо перечисленных в действующем правиле «Базовой корзины», есть отдельный канал: московская цена по правилу сети + свежий остаток конкретного обычного филиала. Прочие цены физических магазинов и личный адрес доставки пока не подтверждены. Это ограниченный перечень, не весь ассортимент."},
    {"id": "lenta", "name": "Лента", "kind": "official_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": True, "reason": "Прямой API онлайн-самовывоза locc; для пустых каталогов — изолированная фоновая сессия сайта Ленты. Коды проверяются по официальному справочнику и каждому товару. Цены по карте отмечены. Цена полки и КБЖУ неизвестны."},
    {"id": "pyaterochka", "name": "Пятёрочка", "kind": "native_api", "implemented": True, "catalog_implemented": True, "access_mode": "headless_api", "browser_assist": False, "agent_browser_primary": False, "login_supported": False, "reason": "Прямой API выбранных розничных филиалов через отдельный процесс без окон. Границы карты рассчитываются по текущему радиусу; Едадил — отдельный ограниченный резервный канал."},
    {"id": "magnit", "name": "Магнит", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": True, "reason": "Каталог «В магазине» конкретных филиалов. Онлайн-самовывоз — другой режим. Предложения с неразрешённым расхождением цены сайта и API исключаются."},
    {"id": "globus", "name": "Глобус", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": True, "reason": "Каталог выбранного гипермаркета; доставка по адресу не подтверждена."},
    {"id": "winelab", "name": "ВинЛаб", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": False, "reason": "Выбираются конкретные точки в радиусе; обычная цена BASE и остаток сверяются в независимых анонимных сессиях. Цены GOLD не подставляются вместо обычных."},
    {"id": "spar", "name": "SPAR", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": True, "reason": "Нативный поиск и доступные этикетки; адрес доставки и остаток требуют выбора на сайте."},
    {"id": "perekrestok", "name": "Перекрёсток", "implemented": True, "catalog_implemented": True, "access_mode": "api", "agent_browser_primary": False, "browser_assist": False, "reason": "Прямой розничный каталог всех найденных филиалов через изолированный процесс без окон. Код филиала проверяется в каждом ответе с ценами."},
    {"id": "lavka", "name": "Яндекс Лавка", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": False, "excluded_by_user": True, "reason": "Исключена пользователем: анонимный каталог не отражает персональные цены его аккаунта. Не использовать в поиске и сравнениях до отдельного разрешения."},
    {"id": "chizhik", "name": "Чижик", "kind": "edadeal_promotions", "implemented": True, "catalog_implemented": True, "access_mode": "api", "sales_channel": "edadeal", "reason": "Едадил публикует акции 12 найденных магазинов Чижика в пределах 3 км от Амурской; точки фильтруются по текущему радиусу. Полный ассортимент и каталог доставки неизвестны."},
    {"id": "fixprice", "name": "Fix Price", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": False, "reason": "Фоновый каталог выбранного магазина и КБЖУ. Ближайшие точки в 1,3 км; при радиусе 1 км доступны лишь неподтверждённые региональные цены."},
    {"id": "ozon_fresh", "background_web_supported": False, "name": "Ozon Fresh", "kind": "native_api", "implemented": True, "catalog_implemented": True, "access_mode": "headless_api", "reason": "Прямой API Fresh через отдельный процесс без окон. Выбранный дом проверяется в поиске и каждой карточке; обычная цена отделена от цены по карте Ozon."},
    {"id": "yarche_online", "name": "Ярче! — закрытый интернет-магазин", "implemented": True, "catalog_implemented": False, "access_mode": "closed", "service_closed": True, "login_supported": False, "reason": "Официальный интернет-магазин сообщает о прекращении работы с 1 ноября 2026. Розничная сеть продолжает работать; её остатки не подключены."},
    {"id": "monetka", "name": "Монетка", "kind": "official_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": True, "reason": "Ограниченная нативная витрина именно Монетки. Ответ московского хаба пустой; это не доказательство отсутствия доставки или товаров."},
    {"id": "dixy", "name": "Дикси", "kind": "multi_channel_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "sales_channel": "multiple", "sales_channels": ["dixy_web_store", "direct", "edadeal"], "login_supported": False, "reason": "Адресный каталог сайта через изолированный фоновый процесс: официальный список всех физических магазинов, до четырёх подсказок на филиал, продолжение сетевого индекса с проверкой цены каждого артикула. Акции Едадила остаются отдельным каналом. Каталог сайта не подтверждает полный ассортимент, цену на кассе или физический остаток."},
    {"id": "auchan", "name": "Ашан", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": True, "reason": "Для ближайших физических магазинов работает нативный сканер по EAN и ID филиала: первые 12 кандидатов, без входа. Остаток и карточки со скидочными условиями пока не подтверждены. Если физических филиалов рядом нет, онлайн-каталог доставки проверяется отдельно."},
    {"id": "metro", "name": "METRO", "kind": "website_api", "implemented": True, "catalog_implemented": True, "access_mode": "api", "login_supported": True, "reason": "Нативный METRO проверяет выбранный дом, режим доставки и обслуживающий ТЦ перед и после запроса каталога; минимум заказа и неизвестная доставка показываются явно."},
    {"id": "okey", "name": "О’КЕЙ", "implemented": True, "catalog_implemented": False, "access_mode": "redirect", "alias_of": "lenta", "login_supported": False, "reason": "Официальный сайт доставки перенаправляет в Ленту; предложения Ленты учитываются один раз."},
    {"id": "samokat", "name": "Самокат", "implemented": True, "catalog_implemented": True, "access_mode": "headless_api", "background_web_supported": False, "reason": "Прямой фоновый адресный каталог с проверкой выбранного дома и склада."},
    {"id": "kuper", "name": "Купер", "implemented": True, "catalog_implemented": False, "access_mode": "access_guard", "login_supported": False, "reason": "Список точек по координатам доступен через HTTP. Товарный API требует клиентский токен; цены и выбранный дом пока не подтверждены."},
]
