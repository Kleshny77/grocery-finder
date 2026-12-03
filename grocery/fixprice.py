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
from .budget import BudgetClient, BudgetExceeded

from .models import Nutrition, Offer, SearchRequest, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number, nutrition_from_text


BASE = "https://api.fix-price.com/buyer/v1"
ACCESS_STOPS = {401:"needs_login", 403:"http_forbidden", 429:"rate_limited"}
CATALOG_STOPS = {*ACCESS_STOPS.values(), "request_budget"}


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


def variant_observations(detail, observed_at):
    rows = detail.get("variants")
    if not isinstance(rows, list):
        return []
    seen = set()
    observations = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen:
            continue
        seen.add(row["id"])
        labels = [clean(item.get("value")) for item in (row.get("properties") or [])
                  if isinstance(item, dict) and item.get("alias") == "variant" and clean(item.get("value"))]
        if not labels:
            continue
        price, count = number(row.get("price")), number(row.get("count"))
        barcode = str(row.get("barcode") or "")
        observations.append({"id":str(row["id"]), "labels":labels, "observed_at":observed_at,
            "published_price_rub":price if price is not None and price > 0 else None,
            "catalog_quantity":int(count) if count is not None and count >= 0 and count.is_integer() else None,
            "published_barcode":barcode if re.fullmatch(r"\d{8}|\d{12,14}", barcode) else None})
    return observations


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
        offers, seen = [], set()
        read = {"search_total":None, "search_rows":0, "search_pages":0, "search_complete":False, "stop_reason":None}
        page_size = min(40, req.per_source_limit)
        for page in range(1, math.ceil(req.per_source_limit / page_size) + 1):
            try:
                response = await self._read(client, "POST", "/product/search",
                    params={"autocomplete": 0, "page": page, "sort": "min", "limit": page_size},
                    json={"searchText": req.query, "filter": {"brand": [], "price": []}})
                data = response.json()
            except BudgetExceeded:
                read["stop_reason"] = "request_budget"
                break
            except httpx.HTTPStatusError as error:
                read["stop_reason"] = ACCESS_STOPS.get(error.response.status_code, "search_read_failed")
                break
            except (httpx.RequestError, ValueError):
                read["stop_reason"] = "search_read_failed"
                break
            if not isinstance(data, dict):
                read["stop_reason"] = "invalid_search_page"
                break
            observed = now()
            if data.get("zeroQueries") is True:
                read.update(search_pages=page, search_complete=page == 1, stop_reason="no_keyword_results")
                break
            products = data.get("products")
            if not isinstance(products, list) or not all(isinstance(row, dict) and row.get("id") for row in products):
                read["stop_reason"] = "invalid_search_page"
                break
            total = number(response.headers.get("x-count"))
            total = int(total) if total is not None and total >= 0 and total.is_integer() else None
            if page > 1 and total != read["search_total"]:
                read["stop_reason"] = "search_total_changed"
                break
            keys = {(str(row["id"]), str(row.get("variantId") or "")) for row in products}
            if len(keys) != len(products) or seen.intersection(keys):
                read["stop_reason"] = "overlapping_page"
                break
            seen.update(keys)
            read.update(search_total=total, search_rows=len(seen), search_pages=page)
            for product in products:
                ident, url = product.get("id"), str(product.get("url") or "")
                price = number(product.get("price"))
                if (not price or price <= 0
                        or product.get("forbidden") is True or product.get("active") is False
                        or not url.startswith("produkty-i-napitki/")):
                    continue
                variant_id = product.get("variantId")
                note = ("Цена каталога выбранного магазина Fix Price. Физический остаток не подтверждён."
                        if store else "Региональная цена Москвы. Магазин товара и доставка по адресу не подтверждены.")
                offer = finalize_offer(Offer(id=f"{ident}:{variant_id}" if variant_id else str(ident),
                    catalog_product_id=str(ident), source=self.id,
                    package_revision=f"fixprice-variant:{variant_id}" if variant_id else None,
                    name=clean(product.get("title")), price_rub=price,
                    url="https://fix-price.com/catalog/" + url, observed_at=observed,
                    store=store, store_context_verified=bool(store),
                    price_context_method="store_card_and_native_store_headers" if store else None,
                    fulfillment="pickup" if store else "catalog",
                    evidence_urls=[BASE + "/product/search", BASE + ("/store/" + store.id if store else "/location/city/3")],
                    warnings=[note], metrics={"catalog_read":{"scope":"branch_keyword_search" if store else "city_keyword_search",
                        "declared_variant_count":product.get("variantCount") if type(product.get("variantCount")) is int else None}}))
                if relevance(offer, req):
                    offers.append(offer)
            if total is not None and len(seen) == total:
                read.update(search_complete=True, stop_reason="end")
                break
            if len(products) < page_size:
                read["stop_reason"] = "short_page" if total is not None else "total_unreported"
                break
        else:
            read["stop_reason"] = "search_page_limit"
        # A bounded label pass; searching never scans the whole category.
        for offer in offers[:4] if read["stop_reason"] not in CATALOG_STOPS else []:
            try:
                detail_path = "/product/" + offer.catalog_product_id
                detail = (await self._read(client, "GET", detail_path)).json()
                if str(detail.get("id")) == offer.catalog_product_id and clean(detail.get("title")) == offer.name:
                    offer.nutrition = product_nutrition(detail)
                    offer.evidence_urls.append(BASE + detail_path)
                    offer.metrics["catalog_read"]["variants"] = variant_observations(detail, now())
            except BudgetExceeded:
                read["detail_stop_reason"] = "request_budget"
                break
            except httpx.HTTPStatusError as error:
                if reason := ACCESS_STOPS.get(error.response.status_code):
                    read["detail_stop_reason"] = reason
                    break
                offer.warnings.append("Этикетка КБЖУ не получена.")
            except (httpx.HTTPError, ValueError, TypeError):
                offer.warnings.append("Этикетка КБЖУ не получена.")
        return offers, read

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
                    offers, checked, failed, branches, truncated = [], [], [], [], False
                    stop_reason = None
                    for store in nearby:
                        branch = {"store_id":store.id, "address":store.address, "distance_m":store.distance_m}
                        branches.append(branch)
                        if stop_reason:
                            branch.update(state="not_checked", reason=stop_reason)
                            continue
                        try:
                            if store.id not in pfms:
                                raise ValueError("Missing store catalog code")
                            found, read = await self._shop_catalog(store, pfms[store.id], req)
                            offers.extend(found)
                            if read["search_pages"]:
                                checked.append(store.id)
                            stop = read.get("detail_stop_reason") or read["stop_reason"]
                            if stop in CATALOG_STOPS:
                                stop_reason = stop
                            branch.update(read, state="offers" if found else "no_matches" if read["search_complete"]
                                          else "not_checked" if stop_reason else "unavailable")
                            truncated |= not read["search_complete"]
                        except BudgetExceeded:
                            stop_reason = "request_budget"
                            branch.update(state="not_checked", reason=stop_reason)
                        except httpx.HTTPStatusError as error:
                            stop_reason = ACCESS_STOPS.get(error.response.status_code)
                            failed.append(store.id)
                            branch.update(state="unavailable", reason=stop_reason or "store_catalog_unverified")
                        except (httpx.HTTPError, ValueError, TypeError):
                            failed.append(store.id)
                            branch.update(state="unavailable", reason="store_catalog_unverified")
                    note = f"Каталог выбранного магазина прочитан для {len(checked)} из {len(nearby)} точек в радиусе. Остатки на полке неизвестны."
                    if failed:
                        note += " Не удалось прочитать точки: " + ", ".join(failed) + "."
                    return SourceResult(source=self.id, status="partial" if checked or stop_reason else "error",
                        error_code=stop_reason, read_method="api" if checked else "access_check", offers=offers,
                        stores=nearby, truncated=truncated or bool(stop_reason or failed), message=note,
                        browser_evidence={"checked_store_ids": checked, "failed_store_ids": failed,
                                          "branches": branches, "stop_reason": stop_reason,
                                          "context_method": "store_card_and_native_store_headers"})
                await self._read(client, "POST", "/auth/check")
                if not client.headers.get("X-Key"):
                    raise ValueError("Анонимная сессия недоступна")
                offers, read = await self._catalog(client, req)
                if stores:
                    place = f"По нативному списку в радиусе {req.location.radius_m} м точек нет; ближайшая — {stores[0].distance_m} м, {stores[0].address}."
                else:
                    place = "Список не подтвердил действующие магазины поблизости."
                stop = read.get("detail_stop_reason") or read["stop_reason"]
                return SourceResult(source=self.id, status="partial", offers=offers,
                                    stores=stores[:5], truncated=not read["search_complete"] or bool(read.get("detail_stop_reason")),
                                    error_code=stop if stop in CATALOG_STOPS else None,
                                    read_method="api" if read["search_pages"] else "access_check",
                                    browser_evidence={"region_search":read},
                                    message=place + " Свежий нативный поиск московского каталога. Местная цена, остаток и доставка неизвестны.")
        except BudgetExceeded:
            return SourceResult(source=self.id, status="partial", read_method="access_check", truncated=True,
                                error_code="request_budget", message="Исчерпан лимит запросов Fix Price.")
        except (httpx.HTTPError, ValueError, TypeError):
            return SourceResult(source=self.id, status="network_blocked", read_method="access_check",
                                message="Нативный поиск Fix Price недоступен. Местная цена, остаток и доставка не проверены.")
