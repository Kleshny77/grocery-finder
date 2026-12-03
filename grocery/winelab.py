"""Public Winelab pickup reads using the site's native selected-POS flow.

Each store has its own anonymous session. No account session or injected POS
cookie is used. The current first-party StoreFinder/POSService implements the
same /store-finder/pos POST and /view/POSSelectorComponentController/json read.
"""
from __future__ import annotations

import asyncio
import math
import re
from urllib.parse import urljoin

import httpx
from .budget import BudgetClient, BudgetExceeded, current_budget

from .models import Offer, SearchRequest, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number, nutrition_from_text
from .ranking import normalized_address
from .store_hours import winelab_hours


BASE = "https://www.winelab.ru"
CONTEXT = "/view/POSSelectorComponentController/json"


def ordinary_price(product: dict) -> float | None:
    """BASE is the ordinary native price, unlike GOLD/PURPLE/card tiers."""
    prices = list(product.get("volumePrices") or [])
    if isinstance(product.get("price"), dict):
        prices.append(product["price"])
    for price in prices:
        if not isinstance(price, dict):
            continue
        value = number(price.get("value"))
        if (price.get("currencyIso") == "RUB" and price.get("priceTagColor") == "BASE"
                and number(price.get("minQuantity")) == 1 and value and value > 0):
            return value
    return None


def _csrf(html: str) -> str | None:
    # The token stays in this process and is never included in evidence/results.
    for tag in re.findall(r"<input\b[^>]*>", html, re.I):
        attrs = dict((key.lower(), value) for key, _, value in
                     re.findall(r"([\w-]+)\s*=\s*([\"'])(.*?)\2", tag))
        if attrs.get("name") == "CSRFToken":
            return attrs.get("value") or None
    return None


def _address_key(address: str | None) -> str:
    # Store details include a trailing postal code that the selector omits.
    return normalized_address(re.sub(r",\s*\d{6}$", "", clean(address)))


def _selected(context: dict, store: Store) -> bool:
    address = _address_key(context.get("formattedAddress"))
    return bool(address and address == _address_key(store.address)
                and context.get("currentPosName") == store.id
                and context.get("favouritePosName") == store.id)


class WinelabNative:
    id, name = "winelab", "ВинЛаб"

    def __init__(self, client_factory=None):
        self.client_factory = client_factory or (lambda: BudgetClient(
            timeout=httpx.Timeout(18, connect=8), follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0 PersonalGroceryFinder/0.1",
                     "X-Requested-With": "XMLHttpRequest", "Cache-Control": "no-cache"}))

    async def _json(self, client, path, **kwargs):
        response = await client.get(BASE + path, **kwargs)
        response.raise_for_status()
        return response.json()

    async def _nearby(self, client, req):
        found, truncated = {}, False
        # q is required even when geographic sorting is requested by native UI.
        for page in range(10):
            data = await self._json(client, "/store-finder", params={
                "q": "", "latitude": req.location.latitude, "longitude": req.location.longitude,
                "sort": "distance-asc", "old": "true", "page": page})
            rows = data.get("data") or []
            distances = []
            for row in rows:
                lat, lon = number(row.get("latitude")), number(row.get("longitude"))
                if lat is None or lon is None or not row.get("name"):
                    continue
                metres = distance(req.location.latitude, req.location.longitude, lat, lon)
                distances.append(metres)
                if metres <= req.location.radius_m:
                    found[str(row["name"])] = (lat, lon)
            pages = number(data.get("pages"))
            if not rows or (pages is not None and page + 1 >= pages):
                break
            # First-party distance-asc order is checked against actual coordinates.
            if distances and distances == sorted(distances) and distances[-1] > req.location.radius_m:
                break
        else:
            truncated = True
        return found, truncated

    async def _store(self, code, coords, req):
        from .ranking import relevance

        async with self.client_factory() as client:
            details = await self._json(client, f"/stores/{code}/json")
            point = details.get("geoPoint") or {}
            lat, lon = number(point.get("latitude")), number(point.get("longitude"))
            address = clean((details.get("address") or {}).get("formattedAddress") or details.get("storeContent"))
            if (details.get("name") != code or details.get("active") is not True or not address
                    or lat is None or lon is None or distance(lat, lon, *coords) > 30
                    or distance(req.location.latitude, req.location.longitude, lat, lon) > req.location.radius_m):
                raise ValueError("Магазин не подтверждён")
            store = Store(id=code, name=self.name, address=address, latitude=lat, longitude=lon,
                          opening_hours=winelab_hours(details),
                          distance_m=distance(req.location.latitude, req.location.longitude, lat, lon))
            form = await client.get(BASE + "/login/popup-form")
            form.raise_for_status()
            token = _csrf(form.text)
            if not token:
                raise ValueError("Нативный выбор магазина недоступен")
            response = await client.post(BASE + "/store-finder/pos",
                                         data={"storeId": code, "CSRFToken": token},
                                         headers={"Referer": BASE + "/store-finder"})
            response.raise_for_status()
            if not _selected(await self._json(client, CONTEXT), store):
                raise ValueError("Выбранный код или адрес ВинЛаба не совпадает с карточкой филиала")
            offers, seen, truncated = [], set(), False
            budget = current_budget.get()
            for page in range(min(5, math.ceil(req.per_source_limit / 20))):
                # The last read verifies the whole branch after the search.
                if budget and budget.remaining() < 2:
                    if page == 0:
                        raise BudgetExceeded("Лимита не хватило на чтение каталога и сверку адреса")
                    truncated = True
                    break
                data = await self._json(client, "/search/results", params={"q": req.query + ":relevance", "page": page})
                observed_at = now()
                products = data.get("results")
                if not isinstance(products, list):
                    raise ValueError("Поиск не вернул список товаров")
                for product in products:
                    ident = str(product.get("code") or "")
                    price = ordinary_price(product)
                    if not ident or ident in seen or not price:
                        continue
                    seen.add(ident)
                    stock = number((product.get("stock") or {}).get("stockLevel"))
                    blocked = (product.get("disabled") is True or product.get("addToCartDisabled") is True
                               or product.get("purchasable") is False or product.get("availableInCurrentStore") is False)
                    availability = "unavailable" if blocked or (stock is not None and stock <= 0) else "confirmed" if stock is not None and stock > 0 else "unknown"
                    # Search recommendations can include unrelated items. The same
                    # relevance gate as comparison is applied before they are kept.
                    offer = finalize_offer(Offer(
                        id=ident, catalog_product_id=ident, source=self.id, name=clean(product.get("name")), price_rub=price,
                        store=store, fulfillment="pickup", store_context_verified=True,
                        price_context_method="winelab_pos_code_and_address_readback",
                        stock=stock, availability=availability, observed_at=observed_at,
                        url=urljoin(BASE, str(product.get("url") or f"/product/{ident}")),
                        evidence_urls=[BASE + f"/stores/{code}/json", BASE + CONTEXT,
                                       BASE + "/search/results"],
                        nutrition=nutrition_from_text(product.get("nutrition") or ""),
                        warnings=["Обычная цена BASE; персональные и карточные цены не учтены."]))
                    if relevance(offer, req):
                        offers.append(offer)
                pagination = data.get("pagination") or {}
                page_count = number(pagination.get("numberOfPages"))
                if page_count is not None and page + 1 >= page_count:
                    truncated = False
                    break
                if not products:
                    truncated = page_count is not None
                    break
                truncated = True
            # A context change invalidates the whole response, not just its label.
            if not _selected(await self._json(client, CONTEXT), store):
                raise ValueError("Контекст магазина изменился")
            return store, offers, truncated

    async def search(self, req: SearchRequest) -> SourceResult:
        try:
            async with self.client_factory() as client:
                nearby, truncated = await self._nearby(client, req)
        except BudgetExceeded:
            return SourceResult(source=self.id, status="partial", read_method="access_check", truncated=True,
                                error_code="request_budget", message="Исчерпан лимит чтения справочника ВинЛаба.")
        except (httpx.HTTPError, ValueError, TypeError):
            return SourceResult(source=self.id, status="network_blocked", read_method="access_check",
                                message="Нативный список магазинов ВинЛаб недоступен; местные цены и остатки не проверены.")
        if not nearby:
            if truncated:
                return SourceResult(source=self.id, status="partial", read_method="access_check", truncated=True,
                                    message="Прочитана часть справочника; филиалы в радиусе пока не сопоставлены.")
            return SourceResult(source=self.id, status="unsupported_region",
                                message="В официальном справочнике нет филиала ВинЛаба в заданном радиусе.")
        targets = sorted(nearby.items(), key=lambda item: (distance(
            req.location.latitude, req.location.longitude, *item[1]), item[0]))
        budget = current_budget.get()
        max_store_reads = 5 + min(5, math.ceil(req.per_source_limit / 20))
        stores, offers, branches = [], [], []
        index, not_checked = 0, 0
        while index < len(targets):
            remaining = budget.remaining() if budget else 3 * max_store_reads
            if remaining < 6:
                pending = targets[index:]
                branches.extend(dict(store_id=code, state="not_checked", reason="request_budget")
                                for code, _ in pending)
                not_checked += len(pending)
                break
            count = min(3, max(1, remaining // max_store_reads))
            batch = targets[index:index + count]
            index += len(batch)
            results = await asyncio.gather(*(self._store(code, coords, req) for code, coords in batch),
                                           return_exceptions=True)
            for (code, _), result in zip(batch, results):
                if isinstance(result, BudgetExceeded):
                    not_checked += 1
                    branches.append(dict(store_id=code, state="not_checked", reason="request_budget"))
                    continue
                if isinstance(result, (httpx.HTTPError, ValueError, TypeError)):
                    branches.append(dict(store_id=code, state="unavailable", reason="store_context_unverified"))
                    continue
                if isinstance(result, BaseException):
                    raise result
                store, products, limited = result
                stores.append(store)
                offers.extend(products)
                truncated |= limited
                branches.append(dict(store_id=code, address=store.address, truncated=limited,
                                     state="offers" if products else "unavailable" if limited else "no_matches"))
        failed = len(nearby) - len(stores) - not_checked
        partial = truncated or bool(failed or not_checked)
        return SourceResult(source=self.id, status="partial" if not_checked or (stores and partial) else "ok" if stores else "error",
                            offers=offers, stores=stores, truncated=partial,
                            error_code="request_budget" if not_checked else None,
                            read_method="api" if stores else "access_check",
                            browser_evidence={"branches": branches, "verified_branch_count": len(stores)},
                            message=f"ВинЛаб: подтверждено {len(stores)} из {len(nearby)} точек. "
                                    f"Недоступно {failed}, пропущено по лимиту {not_checked}. "
                                    "Филиал проверяется до и после поиска. Показана обычная цена BASE.")
