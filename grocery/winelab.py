"""Public Winelab pickup reads using the site's native selected-POS flow.

Each store has its own anonymous session. No account session or injected POS
cookie is used. The current first-party StoreFinder/POSService implements the
same /store-finder/pos POST and /view/POSSelectorComponentController/json read.
"""
from __future__ import annotations

import asyncio
import math
import re
import sqlite3
import time
from urllib.parse import urljoin

import httpx
from .budget import BudgetClient, BudgetExceeded, current_budget

from .models import Offer, SearchRequest, SourceResult, Store, now
from .normalize import amount_from_name, assorted_product, clean, distance, finalize_offer, number, nutrition_from_text
from .product_media import WINELAB_PHOTO_PAUSE, attach_photo, image_retry_after, verify_photo, winelab_image_sku
from .ranking import normalized_address
from .store_hours import winelab_hours


BASE = "https://www.winelab.ru"
CONTEXT = "/view/POSSelectorComponentController/json"
FIRST_PAGE_REQUESTS = 6


class PosReadError(ValueError):
    def __init__(self, code: str, *, details=None):
        super().__init__(code)
        self.code = code
        self.details = details


def failure_code(error):
    if isinstance(error,PosReadError):
        return error.code
    if isinstance(error,httpx.HTTPStatusError):
        return {401:"needs_login",403:"http_forbidden",429:"rate_limited"}.get(
            error.response.status_code,"catalog_read_failed")
    if isinstance(error,httpx.TimeoutException):
        return "timeout"
    return "catalog_read_failed"


def ordinary_price(product: dict) -> float | None:
    """BASE is the ordinary native price, unlike GOLD/PURPLE/card tiers."""
    volume = product.get("volumePrices")
    prices = list(volume) if isinstance(volume,list) else []
    if isinstance(product.get("price"), dict):
        prices.append(product["price"])
    accepted = set()
    for price in prices:
        if not isinstance(price, dict):
            continue
        raw = price.get("value")
        if not (type(raw) in (int,float) or isinstance(raw,str) and re.fullmatch(r"\d+(?:[.,]\d+)?",raw.strip())):
            continue
        value = number(raw)
        minimum = price.get("minQuantity")
        single = (type(minimum) in (int,float) and minimum==1 or
                  isinstance(minimum,str) and re.fullmatch(r"1(?:[.,]0+)?",minimum.strip()))
        if (price.get("currencyIso") == "RUB" and price.get("priceTagColor") == "BASE"
                and single
                and value and value > 0 and math.isfinite(value)):
            accepted.add(value)
    return next(iter(accepted)) if len(accepted)==1 else None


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


def nonnegative_integer(raw):
    if isinstance(raw,str) and raw.isascii() and raw.isdecimal():
        return int(raw)
    if type(raw) is int and raw>=0:
        return raw
    if raw is not None:
        raise PosReadError("schema_changed")
    return None


def published_stock_state(quantity, preorder, blocked):
    if type(quantity) is not int or quantity < 0:
        return "unknown"
    if quantity > 0 and preorder is not True and not blocked:
        return "in_stock"
    if quantity == 0 and preorder is not True:
        return "out_of_stock"
    return "unknown"


def order_blocked(product):
    return (product.get("disabled") is True or product.get("addToCartDisabled") is True
            or product.get("purchasable") is False or product.get("availableInCurrentStore") is False)


def exact_title(name):
    return isinstance(name,str) and not assorted_product(name) and amount_from_name(name)[0] is not None


def primary_photo(product, sku):
    images = product.get("images")
    if not isinstance(images,list):
        return None
    primary = [image.get("url") for image in images if isinstance(image,dict)
               and image.get("format")=="product" and image.get("imageType")=="PRIMARY"]
    if len(primary)==1 and winelab_image_sku(primary[0])==sku:
        return primary[0]
    return None


def stock_observation(product, ident, store, observed_at):
    stock = product.get("stock")
    raw = stock.get("stockLevel") if isinstance(stock, dict) else None
    quantity = raw if type(raw) is int and raw >= 0 else None
    if isinstance(raw, str) and re.fullmatch(r"0|[1-9][0-9]*", raw):
        try:
            quantity = int(raw)
        except ValueError:
            pass
    preorder = product.get("isPreorder")
    preorder = preorder if type(preorder) is bool else None
    blocked = order_blocked(product)
    observation = dict(retailer_article=ident, store_id=store.id, store_address=store.address,
                observed_at=observed_at, catalog_quantity=quantity, preorder=preorder,
                order_blocked=blocked, published_availability=published_stock_state(quantity, preorder, blocked),
                nutrition_status="not_read", physical_stock_verified=False)
    if isinstance(product.get("name"),str) and (name := clean(product["name"])):
        observation["name"] = name
        observation["exact_variant"] = exact_title(name) and product.get("url")==f"/product/{ident}"
        if observation["exact_variant"] and (url := primary_photo(product,ident)):
            observation["photo_candidate"] = url
    return observation


def native_offer(product, store, inventory):
    price = ordinary_price(product)
    name = inventory.get("name")
    if price is None or not name:
        return None
    published = inventory["published_availability"]
    availability = {"in_stock":"confirmed", "out_of_stock":"unavailable"}.get(published,"unknown")
    if inventory["order_blocked"]:
        availability = "unavailable"
    # Generic offer consumers interpret any numeric stock as immediate availability.
    stock = inventory["catalog_quantity"] if published != "unknown" else None
    ident = inventory["retailer_article"]
    offer = finalize_offer(Offer(
        id=ident,catalog_product_id=ident,source="winelab",name=name,price_rub=price,
        store=store,fulfillment="pickup",store_context_verified=True,
        price_context_method="winelab_pos_code_and_address_readback",
        stock=stock,availability=availability,observed_at=inventory["observed_at"],
        url=urljoin(BASE,str(product.get("url") or f"/product/{ident}")),
        evidence_urls=[BASE+f"/stores/{store.id}/json",BASE+CONTEXT,BASE+"/search/results"],
        nutrition=nutrition_from_text(product.get("nutrition") or ""),
        warnings=["Обычная цена BASE; персональные и карточные цены не учтены."]))
    if photo := inventory.get("photo_candidate"):
        attach_photo(offer,ident,name,[photo],inventory["observed_at"])
    return offer


class WinelabNative:
    id, name = "winelab", "ВинЛаб"

    def __init__(self, client_factory=None):
        self.client_factory = client_factory or self.default_client
        self.runtime = None

    @staticmethod
    def default_client():
        return BudgetClient(
            timeout=httpx.Timeout(18, connect=8), follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0 PersonalGroceryFinder/0.1",
                     "X-Requested-With": "XMLHttpRequest", "Cache-Control": "no-cache"})

    async def _json(self, client, path, **kwargs):
        response = await client.get(BASE + path, **kwargs)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload,dict):
            raise PosReadError("schema_changed")
        return payload

    async def _verify_listing_photo(self, client, url):
        from .catalog_queue import CURSOR_FAILURE_COOLDOWN, CatalogQueue

        queue = None
        try:
            if self.runtime is not None:
                queue = CatalogQueue(self.runtime)
                if queue.source_retry_after(WINELAB_PHOTO_PAUSE)>time.time():
                    return None
            try:
                async with asyncio.timeout(3):
                    photo = await verify_photo(client,self.id,url)
                    return photo if photo["state"]=="working" else None
            except httpx.HTTPStatusError as error:
                if queue is not None:
                    queue.pause_source(WINELAB_PHOTO_PAUSE,image_retry_after(error,cooldown=CURSOR_FAILURE_COOLDOWN))
        except (TimeoutError,httpx.HTTPError,BudgetExceeded,OSError,sqlite3.Error):
            pass
        return None

    async def _nearby(self, client, req):
        found, truncated = {}, False
        # q is required even when geographic sorting is requested by native UI.
        for page in range(10):
            data = await self._json(client, "/store-finder", params={
                "q": "", "latitude": req.location.latitude, "longitude": req.location.longitude,
                "sort": "distance-asc", "old": "true", "page": page})
            rows = data.get("data")
            if not isinstance(rows,list) or not all(isinstance(row,dict) for row in rows):
                raise PosReadError("schema_changed")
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

    async def _page(self, client, req, page):
        # The site takes a one-based request and returns a zero-based currentPage.
        data = await self._json(client,"/search/results",params={"q":req.query+":relevance","page":page+1})
        rows = data.get("results")
        metadata = data.get("pagination") or {}
        if (not isinstance(rows,list) or not all(isinstance(row,dict) for row in rows)
                or not isinstance(metadata,dict)):
            raise PosReadError("schema_changed")
        ids = [str(row["code"]) for row in rows
               if type(row.get("code")) in (str,int) and str(row["code"]).strip()]
        if len(ids)!=len(rows) or len(set(ids))!=len(ids):
            raise PosReadError("overlapping_page")
        raw_page = metadata.get("currentPage")
        # The public search can omit page metadata or use sentinel values.
        reported_page = None if raw_page in (-1,"-1") else nonnegative_integer(raw_page)
        if reported_page is not None and reported_page!=page:
            raise PosReadError("pagination_ignored")
        count = nonnegative_integer(metadata.get("numberOfPages"))
        total = nonnegative_integer(metadata.get("totalNumberOfResults"))
        page_size = nonnegative_integer(metadata.get("pageSize"))
        if ((count is not None and page>=count and (page or rows))
                or (page_size and len(rows)>page_size)):
            raise PosReadError("schema_changed")
        return rows,ids,count,total

    def _checkpoint(self, req, store):
        return dict(source=self.id,query=req.query,sales_channel="direct",scope="search_results",
                    store=store.model_dump(),winelab_locator_only=not store.address,
                    offset=0,next_offset=0,winelab_next_page=0,winelab_page_count=None,total_index_hits=None,
                    pages_read=0,boundary_ids=[],product_ids=[])

    async def _store(self, code, coords, req, state=None, max_pages=None):
        from .ranking import relevance

        async with self.client_factory() as client:
            details = await self._json(client, f"/stores/{code}/json")
            point = details.get("geoPoint") or {}
            lat, lon = number(point.get("latitude")), number(point.get("longitude"))
            address = clean((details.get("address") or {}).get("formattedAddress") or details.get("storeContent"))
            expected_address = (state.get("store") or {}).get("address") if state else None
            exact_address = _address_key(req.location.address) if req.winelab_store_id else None
            if (details.get("name") != code or details.get("active") is not True or not address
                    or lat is None or lon is None or distance(lat, lon, *coords) > 30
                    or distance(req.location.latitude, req.location.longitude, lat, lon) > req.location.radius_m
                    or expected_address and _address_key(expected_address)!=_address_key(address)
                    or req.winelab_store_id and (code != req.winelab_store_id or not exact_address
                                                 or exact_address != _address_key(address))):
                raise PosReadError("store_context_unverified")
            store = Store(id=code, name=self.name, address=address, latitude=lat, longitude=lon,
                          opening_hours=winelab_hours(details),
                          distance_m=distance(req.location.latitude, req.location.longitude, lat, lon))
            form = await client.get(BASE + "/login/popup-form")
            form.raise_for_status()
            token = _csrf(form.text)
            if not token:
                raise PosReadError("store_context_unverified")
            response = await client.post(BASE + "/store-finder/pos",
                                         data={"storeId": code, "CSRFToken": token},
                                         headers={"Referer": BASE + "/store-finder"})
            response.raise_for_status()
            if not _selected(await self._json(client, CONTEXT), store):
                raise PosReadError("store_context_unverified")
            budget = current_budget.get()
            prior = state or {}
            start = prior.get("winelab_next_page",0)
            offset = prior.get("next_offset",0)
            boundary = prior.get("boundary_ids",[])
            count, total = prior.get("winelab_page_count"),prior.get("total_index_hits")
            page_limit = max_pages if max_pages is not None else min(5,math.ceil(req.per_source_limit/20))
            seen = set(prior.get("seen_ids",[])) | set(boundary)
            offers, priced, ordered, gaps = [], [], [], {}
            stock_observations = []
            pages = 0
            ended, stop, read_failure = False,None,None
            if budget and budget.remaining() < (3 if start else 2):
                raise BudgetExceeded("Лимита не хватило на чтение каталога и сверку адреса")
            try:
                if start:
                    _,ids,known_count,known_total = await self._page(client,req,start-1)
                    if ids!=boundary:
                        raise PosReadError("page_changed",details={"stage":"boundary","cause":"sku_order_changed",
                            "page":start,"old_rows":len(boundary),"new_rows":len(ids),
                            "overlap":len(set(ids).intersection(boundary))})
                    if (known_count,known_total)!=(count,total):
                        raise PosReadError("page_changed",details={"stage":"boundary","cause":"total_changed",
                            "page":start,"old_total":total,"new_total":known_total})
                for page in range(start,start+page_limit):
                    if budget and budget.remaining()<2:
                        stop = "request_budget"
                        break
                    products, ids, next_count, next_total = await self._page(client,req,page)
                    if (start or pages) and (count,total)!=(next_count,next_total):
                        raise PosReadError("page_changed" if state else "catalog_total_changed",
                            details={"stage":"page","cause":"total_changed","page":page+1,
                                     "old_total":total,"new_total":next_total})
                    if repeated := seen.intersection(ids):
                        raise PosReadError("page_changed" if state else "overlapping_page",
                            details={"stage":"page","cause":"repeated_skus","page":page+1,"overlap":len(repeated)})
                    count,total = next_count,next_total
                    after = offset+len(ordered)+len(ids)
                    ended = page+1>=count if count is not None else not ids
                    if (total is not None and (after>total or (ended and after!=total))
                            or not ids and not ended):
                        raise PosReadError("pagination_gap")
                    observed_at = now()
                    for sku,product in zip(ids,products):
                        inventory = stock_observation(product,sku,store,observed_at)
                        stock_observations.append(inventory)
                        offer = native_offer(product,store,inventory)
                        if offer is None:
                            gaps[sku] = "base_price_unverified"
                            continue
                        priced.append(offer)
                        if relevance(offer,req):
                            offers.append(offer)
                    seen.update(ids)
                    ordered.extend(ids)
                    boundary = ids
                    pages += 1
                    if ended:
                        break
            except PosReadError as error:
                stop = error.code
                read_failure = error.details
                ended = False
            if not _selected(await self._json(client, CONTEXT), store):
                raise PosReadError("store_context_unverified")
            if req.winelab_store_id and budget and budget.remaining():
                if card := next((row for row in stock_observations if row.get("photo_candidate")),None):
                    photo = await self._verify_listing_photo(client,card["photo_candidate"])
                    if photo:
                        card["photo"] = photo
                    if offer := next((row for row in priced if row.id==card["retailer_article"]),None):
                        if "photo" in card:
                            if binding := offer.metrics.get("product_photo"):
                                binding["verification"] = photo
                        else:
                            offer.metrics.pop("product_photo",None)
        checkpoint = self._checkpoint(req,store)
        checkpoint.update(offset=offset,next_offset=None if ended else offset+len(ordered),
            winelab_next_page=None if ended else start+pages,winelab_page_count=count,total_index_hits=total,
            boundary_ids=boundary,product_ids=ordered,pages_read=pages,unresolved_product_ids=list(gaps),
            unresolved_reasons=gaps,stop_reason=None if stop=="request_budget" else stop,read_at=time.time())
        branch = dict(store_id=code,address=store.address,truncated=not ended,search_pages=pages,
                      search_rows=len(ordered),search_total=total,search_complete=ended,
                      state="offers" if offers else "no_matches" if ended else "unavailable",
                      stop_reason=stop,pos_readback_verified=True)
        evidence = dict(branches=[branch],pagination=[checkpoint] if pages else [],verified_branch_count=1,
                        stock_observations=stock_observations)
        if read_failure:
            checkpoint["read_failure"] = read_failure
            evidence["read_failure"] = read_failure
        if state is not None and stop=="page_changed":
            evidence["pagination_restart_store_id"] = code
        return SourceResult(source=self.id,status="ok" if ended else "partial",offers=offers,stores=[store],
            catalog_price_evidence=priced,read_method="api",error_code=stop,truncated=not ended,browser_evidence=evidence)

    async def continue_catalog(self, req, state, max_pages):
        expected = Store.model_validate(state["store"])
        try:
            return await self._store(expected.id,(expected.latitude,expected.longitude),req,state,max_pages)
        except BudgetExceeded:
            code = "request_budget"
        except (httpx.HTTPError,ValueError,TypeError) as error:
            code = failure_code(error)
        return SourceResult(source=self.id,status="partial" if code=="request_budget" else "error",
                            read_method="access_check",error_code=code,
                            browser_evidence={"failure_scope":"source" if code in {"needs_login","http_forbidden","rate_limited"}
                                              else "branch"})

    async def search(self, req: SearchRequest) -> SourceResult:
        if code := req.winelab_store_id:
            try:
                budget = current_budget.get()
                if budget and budget.remaining() < FIRST_PAGE_REQUESTS:
                    raise BudgetExceeded("Лимита не хватило на чтение каталога и сверку адреса")
                return await self._store(code,(req.location.latitude,req.location.longitude),req)
            except BudgetExceeded:
                reason = "request_budget"
            except (httpx.HTTPError,ValueError,TypeError) as error:
                reason = failure_code(error)
            upstream_block = reason in {"needs_login","http_forbidden","rate_limited"}
            limited = reason == "request_budget"
            return SourceResult(source=self.id,status="partial" if limited else "error",
                                read_method="access_check",error_code=reason,truncated=True,
                                browser_evidence={"failure_scope":"source" if upstream_block else "branch",
                                                  "branches":[{"store_id":code,"state":"not_checked" if limited else "unavailable",
                                                               "reason":reason}]})
        try:
            async with self.client_factory() as client:
                nearby, truncated = await self._nearby(client, req)
        except BudgetExceeded:
            return SourceResult(source=self.id, status="partial", read_method="access_check", truncated=True,
                                error_code="request_budget", message="Исчерпан лимит чтения справочника ВинЛаба.")
        except (httpx.HTTPError, ValueError, TypeError) as error:
            return SourceResult(source=self.id, status="network_blocked", read_method="access_check",
                                error_code=failure_code(error),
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
        stores, offers, priced, branches, pagination = [], [], [], [], []
        stock_observations = []
        index, not_checked = 0, 0
        access_stop = None

        def append_pending(code, coords, reason, *, checked=False):
            lat,lon = coords
            store = Store(id=code,name=self.name,address="",latitude=lat,longitude=lon,
                          distance_m=distance(req.location.latitude,req.location.longitude,lat,lon))
            checkpoint = self._checkpoint(req,store)
            checkpoint["stop_reason"] = None if reason=="request_budget" else reason
            pagination.append(checkpoint)
            branches.append(dict(store_id=code,state="unavailable" if checked else "not_checked",reason=reason))

        while index < len(targets):
            remaining = budget.remaining() if budget else 3 * max_store_reads
            if access_stop or remaining < FIRST_PAGE_REQUESTS:
                pending = targets[index:]
                for code,coords in pending:
                    append_pending(code,coords,access_stop or "request_budget")
                not_checked += len(pending)
                break
            count = min(3, max(1, remaining // max_store_reads))
            batch = targets[index:index + count]
            index += len(batch)
            results = await asyncio.gather(*(self._store(code, coords, req) for code, coords in batch),
                                           return_exceptions=True)
            for (code, coords), result in zip(batch, results):
                if isinstance(result, BudgetExceeded):
                    not_checked += 1
                    append_pending(code,coords,"request_budget")
                    continue
                if isinstance(result, (httpx.HTTPError, ValueError, TypeError)):
                    reason = failure_code(result)
                    if reason in {"needs_login","http_forbidden","rate_limited"}:
                        access_stop = reason
                    append_pending(code,coords,reason,checked=True)
                    continue
                if isinstance(result, BaseException):
                    raise result
                if checkpoints := result.browser_evidence["pagination"]:
                    stores.extend(result.stores)
                    offers.extend(result.offers)
                    priced.extend(result.catalog_price_evidence)
                    stock_observations.extend(result.browser_evidence.get("stock_observations",[]))
                    truncated |= result.truncated
                    pagination.extend(checkpoints)
                    branches.extend(result.browser_evidence["branches"])
                else:
                    append_pending(code,coords,result.error_code or "catalog_read_failed",checked=True)
        failed = len(nearby) - len(stores) - not_checked
        partial = truncated or bool(failed or not_checked)
        return SourceResult(source=self.id, status="partial" if not_checked or (stores and partial) else "ok" if stores else "error",
                            offers=offers,catalog_price_evidence=priced,stores=stores,truncated=partial,
                            error_code=access_stop or ("request_budget" if not_checked else None),
                            read_method="api" if stores else "access_check",
                            browser_evidence={"branches":branches,"pagination":pagination,
                                              "stock_observations":stock_observations,
                                              "verified_branch_count":len(stores)},
                            message=f"ВинЛаб: подтверждено {len(stores)} из {len(nearby)} точек. "
                                    f"Недоступно {failed}, пропущено по лимиту {not_checked}. "
                                    "Филиал проверяется до и после поиска. Показана обычная цена BASE.")
