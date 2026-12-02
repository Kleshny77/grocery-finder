"""Current public Fix Price keyword search and Moscow store directory.

The native Nuxt client obtains an anonymous X-Key via auth/check before
product/search. This is a disposable session, never a user/account token.
The native shop selector uses x-pfm and x-delivery-type=store:<pfm>.
Each branch has an isolated session and a fresh store-card readback.
"""
from __future__ import annotations

import math
import re

import httpx
from .budget import BudgetClient

from .models import Nutrition, Offer, SearchRequest, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number, nutrition_from_text


BASE = "https://api.fix-price.com/buyer/v1"


def product_nutrition(data):
    labelled = nutrition_from_text(" ".join(clean(item.get("value")) for item in data.get("extraDescriptions") or []
                                            if item.get("alias") == "nutritionalValue"))
    for item in data.get("extraDescriptions") or []:
        value = item.get("value")
        if item.get("alias") == "nutritionalValueSeparated" and isinstance(value, dict):
            label = clean(value.get("description"))
            basis = "100ml" if re.search(r"100\s*(?:мл|ml)", label, re.I) else "100g" if re.search(r"100\s*(?:г|g)", label, re.I) else "unknown"
            fields = {key: number(value.get(source)) for key, source in
                      (("kcal", "energyValue"), ("protein", "protein"), ("fat", "fats"),
                       ("carbs", "carbohydrates"), ("fiber", "fiber"))}
            # The structured energy field has no unit; require the text label.
            fields["kcal"] = labelled.kcal
            return Nutrition(basis=basis, evidence=label, **{k: v for k, v in fields.items() if v is not None and v >= 0})
    return labelled


class FixPriceNative:
    id, name = "fixprice", "Fix Price"

    def __init__(self, client_factory=None):
        self.client_factory = client_factory or (lambda: BudgetClient(
            timeout=httpx.Timeout(18, connect=8), follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0 PersonalGroceryFinder/0.1",
                     "x-city": "3", "Cache-Control": "no-cache"}))

    async def _read(self, client, method, path, **kwargs):
        response = await client.request(method, BASE + path, **kwargs)
        response.raise_for_status()
        # The official response interceptor replaces the anonymous session key.
        # Keep it in the local client only, never in returned data/evidence.
        if response.headers.get("x-key"):
            client.headers["X-Key"] = response.headers["x-key"]
        return response

    async def _catalog(self, client, req, store=None):
        from .ranking import relevance
        offers, seen, truncated = [], set(), False
        page_size = min(40, req.per_source_limit)
        for page in range(1, math.ceil(req.per_source_limit / page_size) + 1):
            response = await self._read(client, "POST", "/product/search",
                params={"autocomplete": 0, "page": page, "sort": "min", "limit": page_size},
                json={"searchText": req.query, "filter": {"brand": [], "price": []}})
            data, observed = response.json(), now()
            if data.get("zeroQueries") is True:
                break
            products = data.get("products") or []
            total = number(response.headers.get("x-count"))
            for product in products:
                ident, url = product.get("id"), str(product.get("url") or "")
                price = number(product.get("price"))
                if (ident is None or str(ident) in seen or not price or price <= 0
                        or product.get("forbidden") is True or product.get("active") is False
                        or not url.startswith("produkty-i-napitki/")):
                    continue
                seen.add(str(ident))
                note = ("Цена каталога выбранного магазина Fix Price. Физический остаток не подтверждён."
                        if store else "Региональная цена Москвы. Магазин товара и доставка по адресу не подтверждены.")
                offer = finalize_offer(Offer(id=str(ident), source=self.id,
                    name=clean(product.get("title")), price_rub=price,
                    url="https://fix-price.com/catalog/" + url, observed_at=observed,
                    store=store, store_context_verified=bool(store),
                    fulfillment="pickup" if store else "catalog",
                    evidence_urls=[BASE + "/product/search", BASE + ("/store/" + store.id if store else "/location/city/3")],
                    warnings=[note]))
                if relevance(offer, req):
                    offers.append(offer)
            truncated = bool(total is not None and page * page_size < total) or (total is None and len(products) >= page_size)
            if not products or (total is not None and page * page_size >= total) or len(products) < page_size:
                break
        # A bounded label pass; searching never scans the whole category.
        for offer in offers[:4]:
            try:
                detail = (await self._read(client, "GET", "/product/" + offer.id)).json()
                if str(detail.get("id")) == offer.id and clean(detail.get("title")) == offer.name:
                    offer.nutrition = product_nutrition(detail)
                    offer.evidence_urls.append(BASE + "/product/" + offer.id)
            except (httpx.HTTPError, ValueError, TypeError):
                offer.warnings.append("Этикетка КБЖУ не получена.")
        return offers, truncated

    async def _shop_catalog(self, expected, pfm, req):
        # All selection headers live in this branch's disposable client.
        async with self.client_factory() as client:
            card = (await self._read(client, "GET", "/store/" + expected.id)).json()
            if (str(card.get("id")) != expected.id or str(card.get("pfm")) != pfm
                    or clean(card.get("address")) != expected.address
                    or card.get("isActive") is not True or card.get("temporarilyClosed") is True
                    or number(card.get("latitude")) is None or number(card.get("longitude")) is None
                    or distance(expected.latitude, expected.longitude, float(card["latitude"]), float(card["longitude"])) > 30):
                raise ValueError("Fix Price store card mismatch")
            await self._read(client, "POST", "/auth/check")
            if not client.headers.get("X-Key"):
                raise ValueError("Fix Price anonymous session unavailable")
            client.headers.update({"x-pfm": pfm, "x-delivery-type": "store:" + pfm})
            return await self._catalog(client, req, expected)

    async def search(self, req: SearchRequest) -> SourceResult:
        try:
            async with self.client_factory() as client:
                city = (await self._read(client, "GET", "/location/city/3")).json()
                lat, lon = number(city.get("latitude")), number(city.get("longitude"))
                if (city.get("id") != 3 or clean(city.get("title") or city.get("name")) != "Москва"
                        or lat is None or lon is None
                        or distance(req.location.latitude, req.location.longitude, lat, lon) > 80000):
                    return SourceResult(source=self.id, status="unsupported_region",
                                        message="Этот нативный каталог проверен только для московского региона.")
                directory = (await self._read(client, "GET", "/store", params={
                    "cityId": 3, "searchType": "metro", "canPickup": "all", "showTemporarilyClosed": "all"})).json()
                stores, pfms = [], {}
                for row in directory if isinstance(directory, list) else []:
                    lat, lon = number(row.get("latitude")), number(row.get("longitude"))
                    address = clean(row.get("address"))
                    if (str(row.get("cityId")) != "3" or row.get("isActive") is not True
                            or row.get("temporarilyClosed") is True or row.get("warehouse") is True
                            or lat is None or lon is None or not address or row.get("id") is None):
                        continue
                    stores.append(Store(id=str(row["id"]), name=self.name, address=address,
                                        latitude=lat, longitude=lon,
                                        distance_m=distance(req.location.latitude, req.location.longitude, lat, lon)))
                    if row.get("pfm"):
                        pfms[str(row["id"])] = str(row["pfm"])
                stores.sort(key=lambda s: s.distance_m)
                nearby = [s for s in stores if s.distance_m <= req.location.radius_m]
                if nearby:
                    offers, checked, failed, truncated = [], [], [], False
                    for store in nearby:
                        try:
                            if store.id not in pfms:
                                raise ValueError("Missing store catalog code")
                            found, limited = await self._shop_catalog(store, pfms[store.id], req)
                            offers.extend(found)
                            checked.append(store.id)
                            truncated |= limited
                        except (httpx.HTTPError, ValueError, TypeError):
                            failed.append(store.id)
                    note = f"Каталог выбранного магазина прочитан для {len(checked)} из {len(nearby)} точек в радиусе. Остатки на полке неизвестны."
                    if failed:
                        note += " Не удалось прочитать точки: " + ", ".join(failed) + "."
                    return SourceResult(source=self.id, status="partial" if checked else "error", offers=offers,
                        stores=nearby, truncated=truncated, message=note,
                        browser_evidence={"checked_store_ids": checked, "failed_store_ids": failed,
                                          "branches": [{"store_id": s.id, "address": s.address,
                                              "distance_m": s.distance_m,
                                              "state": "unavailable" if s.id in failed else "offers" if any(o.store and o.store.id == s.id for o in offers) else "no_matches"}
                                              for s in nearby],
                                          "context_method": "store_card_and_native_store_headers"})
                await self._read(client, "POST", "/auth/check")
                if not client.headers.get("X-Key"):
                    raise ValueError("Анонимная сессия недоступна")
                offers, truncated = await self._catalog(client, req)
                if nearby:
                    place = f"На карте найдено точек в радиусе: {len(nearby)}; товарный остаток в них не проверен."
                elif stores:
                    place = f"По нативному списку в радиусе {req.location.radius_m} м точек нет; ближайшая — {stores[0].distance_m} м, {stores[0].address}."
                else:
                    place = "Список не подтвердил действующие магазины поблизости."
                return SourceResult(source=self.id, status="partial", offers=offers,
                                    stores=nearby or stores[:5], truncated=truncated,
                                    message=place + " Свежий нативный поиск московского каталога; местная цена, остаток и доставка неизвестны.")
        except Exception:
            return SourceResult(source=self.id, status="network_blocked", read_method="access_check",
                                message="Нативный поиск Fix Price недоступен. Местная цена, остаток и доставка не проверены.")
