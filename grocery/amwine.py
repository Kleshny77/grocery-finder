"""Anonymous, branch-specific catalog; search index finds URLs, product pages price them."""
from __future__ import annotations

import ast
import json
import math
import re
import time
from urllib.parse import unquote, urljoin, urlparse

import httpx
from .budget import BudgetClient, BudgetExceeded, current_budget
from .catalog_progress import observation_day

from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

BASE = "https://amwine.ru"
SELECTOR = BASE + "/local/components/adinadin/shop.select/ajax_call.php?show_all=Y"
AUTOCOMPLETE = "https://autocomplete.diginetica.net/autocomplete"
CARDS_PER_BATCH = 6
SCOPE = "suggestions_then_branch_cards"
ACCESS_STOPS = {"needs_login","http_forbidden","rate_limited"}


class AmwineReadError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def failure_code(error):
    if isinstance(error,AmwineReadError):
        return error.code
    if isinstance(error,httpx.HTTPStatusError):
        return {401:"needs_login",403:"http_forbidden",429:"rate_limited"}.get(
            error.response.status_code,"catalog_read_failed")
    if isinstance(error,httpx.TimeoutException):
        return "timeout"
    return "catalog_read_failed"


class _LiteralNames(ast.NodeTransformer):
    def visit_Name(self, node):
        if node.id not in {"null", "true", "false"}:
            raise ValueError("Unexpected shop literal")
        return ast.copy_location(ast.Constant({"null": None, "true": True, "false": False}[node.id]), node)


def shops_from_html(html):
    match = re.search(r"window\.Adinadin\.shops = (\[.*?\]);\s", html, re.S)
    if not match:
        raise ValueError("Официальный список магазинов не прочитан")
    # Parse data only. Never execute JavaScript supplied by the site.
    return ast.literal_eval(_LiteralNames().visit(ast.parse(match[1], mode="eval")))


def selected_shop(html):
    match = re.search(r'<script[^>]+id="app-address-picker-data"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        raise AmwineReadError("store_context_unverified")
    payload = json.loads(match[1])
    shop = payload.get("currentShop") if isinstance(payload,dict) else None
    if not isinstance(shop,dict):
        raise AmwineReadError("store_context_unverified")
    return shop


def product_from_html(html):
    for text in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("@type") == "Product":
            return row
    raise AmwineReadError("product_context_unverified")


def require_selected(html, store, internal_id):
    selected = selected_shop(html)
    if str(selected.get("ID"))!=internal_id or str(selected.get("XML_ID"))!=store.id:
        raise AmwineReadError("store_context_unverified")
    address = selected.get("formattedAddress") or selected.get("ADDRESS")
    if isinstance(address,str) and clean(address) and normalized_address(address)!=normalized_address(store.address):
        raise AmwineReadError("store_context_unverified")


def card_path(link):
    if not isinstance(link,str) or not link:
        return None
    parsed = urlparse(urljoin(BASE,link))
    decoded = unquote(parsed.path)
    if (parsed.scheme!="https" or parsed.netloc!="amwine.ru" or not decoded.startswith("/catalog/")
            or "\\" in decoded or any(part in (".","..") for part in decoded.split("/"))):
        return None
    return parsed.path


def manifest_rows(raw):
    candidates, index_articles, conflicts = {}, {}, set()
    for row in raw:
        if not isinstance(row,dict) or row.get("available") is False:
            continue
        path = card_path(row.get("link_url"))
        attrs = row.get("attributes")
        articles = attrs.get("article") if isinstance(attrs,dict) else None
        index_id = row.get("id")
        if (not path or type(index_id) not in (str,int) or not str(index_id).strip()
                or not isinstance(articles,list) or len(articles)!=1 or type(articles[0]) not in (str,int)):
            continue
        article = str(articles[0]).strip()
        if not article:
            continue
        index_id = str(index_id)
        if (previous := index_articles.setdefault(index_id,article))!=article:
            conflicts.update((previous,article))
        saved = candidates.setdefault(article,dict(id=index_id,article=article,path=path))
        if saved["path"]!=path:
            conflicts.add(article)
    return [candidate for article,candidate in candidates.items() if article not in conflicts]


def native_offer(product, candidate, store, url):
    article = candidate["article"]
    if str(product.get("sku"))!=article:
        raise AmwineReadError("product_context_unverified")
    name = clean(product.get("name"))
    if not name:
        raise AmwineReadError("product_context_unverified")
    terms = product.get("offers")
    if not isinstance(terms,dict) or terms.get("priceCurrency")!="RUB":
        return None
    raw = terms.get("price")
    if not (type(raw) in (int,float) or isinstance(raw,str) and re.fullmatch(r"\d+(?:[.,]\d+)?",raw.strip())):
        return None
    value = number(raw)
    if not value or value<=0 or not math.isfinite(value):
        return None
    amount,unit = amount_from_name(name)
    unavailable = str(terms.get("availability","")).endswith("OutOfStock")
    return finalize_offer(Offer(id=f"{store.id}:{candidate['id']}",catalog_product_id=candidate["id"],
        source="amwine",name=name,url=url,price_rub=value,amount=amount,amount_unit=unit,store=store,
        store_context_verified=True,catalog_context_verified=True,fulfillment="pickup",observed_at=now(),
        availability="unavailable" if unavailable else "unknown",
        metrics={"catalog_read":{"scope":"branch_product_card","retailer_article":article}},
        evidence_urls=[SELECTOR,url],warnings=["Цена карточки выбранного магазина. Физический остаток неизвестен."]))


class Amwine:
    id, name = "amwine", "Ароматный мир"
    background_http = True

    def __init__(self, transport):
        self.t = transport

    async def nearby(self, req):
        stores = []
        async with BudgetClient(timeout=12, follow_redirects=True) as locator:
            response = await locator.get(SELECTOR)
            response.raise_for_status()
            rows = shops_from_html(response.text)
        for row in rows:
            try:
                lat, lon = float(row["LAT"]), float(row["LON"])
                dist = distance(req.location.latitude, req.location.longitude, lat, lon)
            except (KeyError, ValueError, TypeError):
                continue
            address = clean(row.get("NAME"))
            if row.get("ACTIVE")=="Y" and dist<=req.location.radius_m and address and row.get("ID") and row.get("XML_ID"):
                stores.append((Store(id=str(row["XML_ID"]),name=self.name,address=address,
                    latitude=lat,longitude=lon,distance_m=dist),str(row["ID"])))
        return sorted(stores,key=lambda pair:(pair[0].distance_m,pair[0].id))

    def checkpoint(self, req, store, internal_id):
        return dict(source=self.id,query=req.query,sales_channel="direct",scope=SCOPE,store=store.model_dump(),
            am_internal_id=internal_id,am_candidates=None,am_manifest_day=None,offset=0,next_offset=0,
            total_index_hits=None,pages_read=0,product_ids=[],unresolved_product_ids=[],unresolved_reasons={})

    async def candidates(self, client, html, store, req):
        # This key is provided by the public storefront to its search client.
        key = re.search(r'"diginetica":\{"apiKey":"([A-Za-z0-9]+)"',html)
        if not key:
            raise AmwineReadError("schema_changed")
        search = await client.get(AUTOCOMPLETE,params={"st":req.query,"apiKey":key[1],
            "strategy":"advanced_xname,zero_queries","productsSize":min(req.per_source_limit,20),
            "regionId":store.id,"forIs":"true","showUnavailable":"false","withSku":"true"},
            headers={"Referer":BASE+"/"})
        search.raise_for_status()
        payload = search.json()
        raw = payload.get("products") if isinstance(payload,dict) else None
        if not isinstance(raw,list):
            raise AmwineReadError("schema_changed")
        return manifest_rows(raw),len(raw)

    async def read_branch(self, req, store, internal_id, state, limit):
        checkpoint = self.checkpoint(req,store,internal_id) if state is None else dict(state)
        offset = checkpoint["next_offset"]
        candidates = checkpoint["am_candidates"]
        processed,priced,gaps = [],[],{}
        stop = None
        try:
            budget = current_budget.get()
            if budget and budget.remaining()<3:
                # Selection requires two reads before discovery or a product card.
                raise BudgetExceeded
            async with BudgetClient(timeout=12,follow_redirects=True) as client:
                response = await client.post(BASE+"/local/templates/design2025/ajax/shop/remember.php",data={"id":store.id})
                response.raise_for_status()
                home = await client.get(BASE+"/")
                home.raise_for_status()
                require_selected(home.text,store,internal_id)
                if candidates is None:
                    candidates,count = await self.candidates(client,home.text,store,req)
                    checkpoint.update(am_candidates=candidates,total_index_hits=len(candidates),
                                      am_manifest_day=observation_day(time.time()),am_returned_candidates=count)
                for candidate in candidates[offset:offset+limit]:
                    path = candidate["path"]
                    if card_path(path)!=path:
                        raise AmwineReadError("product_context_unverified")
                    url = BASE+path
                    page = await client.get(url)
                    article = candidate["article"]
                    if page.status_code in {404,410} and card_path(str(page.url))==path:
                        gaps[article] = "card_missing"
                    else:
                        page.raise_for_status()
                        if card_path(str(page.url)) is None:
                            raise AmwineReadError("product_context_unverified")
                        require_selected(page.text,store,internal_id)
                        offer = native_offer(product_from_html(page.text),candidate,store,url)
                        if offer is None:
                            gaps[article] = "numeric_price_missing"
                        else:
                            priced.append(offer)
                    processed.append(article)
        except BudgetExceeded:
            stop = "request_budget"
        except (ValueError,KeyError,TypeError,httpx.HTTPError) as error:
            stop = failure_code(error)

        end = offset+len(processed)
        finished = candidates is not None and end==len(candidates) and not stop
        checkpoint.update(store=store.model_dump(),offset=offset,next_offset=None if finished else end,
            pages_read=len(processed),product_ids=processed,unresolved_product_ids=sorted(gaps),
            unresolved_reasons=gaps,stop_reason=None if stop=="request_budget" else stop,read_at=time.time())
        visible = [offer for offer in priced if relevance(offer,req)]
        stale = sum(reason=="card_missing" for reason in gaps.values())
        verified_cards = len(processed)-stale
        branch = dict(store_id=store.id,address=store.address,offers=len(visible),checked_cards=len(processed),
            stale_cards=stale,verified_product_cards=verified_cards,reason=stop,
            candidate_rows=checkpoint.get("am_returned_candidates"),saved_candidates=checkpoint["total_index_hits"],
            state="offers" if visible else "unavailable" if (stop and stop!="request_budget" or gaps) else
                  "no_matches" if finished else "not_checked")
        return SourceResult(source=self.id,status="partial",error_code=stop,offers=visible,
            catalog_price_evidence=priced,stores=[store],truncated=True,read_method="api",
            browser_evidence=dict(branches=[branch],pagination=[checkpoint],stop_reason=stop,
                verified_branch_count=int(verified_cards>0),
                failure_scope="source" if stop in ACCESS_STOPS else "branch" if stop else None))

    async def continue_catalog(self, req, state, max_pages):
        expected = Store.model_validate(state["store"])
        try:
            matches = [(s,key) for s,key in await self.nearby(req) if s.id==expected.id]
            if len(matches)!=1:
                raise AmwineReadError("store_context_unverified")
            store,internal_id = matches[0]
            if (internal_id!=state["am_internal_id"] or normalized_address(store.address)!=normalized_address(expected.address)
                    or distance(store.latitude,store.longitude,expected.latitude,expected.longitude)>30):
                raise AmwineReadError("store_context_unverified")
        except BudgetExceeded:
            stop = "request_budget"
        except (ValueError,KeyError,TypeError,httpx.HTTPError) as error:
            stop = failure_code(error)
        else:
            return await self.read_branch(req,store,internal_id,state,CARDS_PER_BATCH*max_pages)
        return SourceResult(source=self.id,status="error",error_code=stop,read_method="access_check",
            browser_evidence={"failure_scope":"source" if stop in ACCESS_STOPS else "branch"})

    async def search(self, req):
        try:
            stores = await self.nearby(req)
        except BudgetExceeded:
            return SourceResult(source=self.id,status="partial",error_code="request_budget",read_method="access_check")
        except (ValueError,KeyError,TypeError,httpx.HTTPError) as error:
            return SourceResult(source=self.id,status="network_blocked",error_code=failure_code(error),
                                read_method="access_check")
        offers,priced,branches,pagination = [],[],[],[]
        stop = None
        # Each branch uses its own anonymous session.
        for store,internal_id in stores:
            if stop:
                checkpoint = self.checkpoint(req,store,internal_id)
                checkpoint["stop_reason"] = None if stop=="request_budget" else stop
                pagination.append(checkpoint)
                branches.append(dict(store_id=store.id,address=store.address,state="not_checked",reason=stop))
                continue
            result = await self.read_branch(req,store,internal_id,None,min(req.per_source_limit,CARDS_PER_BATCH))
            offers.extend(result.offers)
            priced.extend(result.catalog_price_evidence)
            branches.extend(result.browser_evidence["branches"])
            pagination.extend(result.browser_evidence["pagination"])
            if result.error_code in ACCESS_STOPS | {"request_budget"}:
                stop = result.error_code
        return SourceResult(source=self.id,status="partial" if stores else "unsupported_region",error_code=stop,
            offers=offers,catalog_price_evidence=priced,stores=[s for s,_ in stores],truncated=True,
            read_method="api",browser_evidence=dict(branches=branches,pagination=pagination,stop_reason=stop,
                scanned_store_count=sum(b["state"]!="not_checked" for b in branches),
                verified_branch_count=sum(bool(b.get("verified_product_cards")) for b in branches)),
            message="Адресные цены карточек из ограниченной выдачи подсказок. Глубина ассортимента филиалов неизвестна.")
