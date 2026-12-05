"""Anonymous, branch-specific catalog; search index finds URLs, product pages price them."""
from __future__ import annotations

import ast
import asyncio
from collections import Counter
import json
import math
import re
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx
from .budget import BudgetClient, BudgetExceeded, current_budget
from .catalog_progress import amwine_nutrition_record, observation_day

from .models import Nutrition, Offer, SourceResult, Store, now
from .normalize import amount_from_name, assorted_product, clean, distance, finalize_offer, number
from .product_media import attach_photo, image_url, verify_photo
from .ranking import normalized_address, relevance

BASE = "https://amwine.ru"
SELECTOR = BASE + "/local/components/adinadin/shop.select/ajax_call.php?show_all=Y"
AUTOCOMPLETE = "https://autocomplete.diginetica.net/autocomplete"
CARDS_PER_BATCH = 6
LISTING_PAGES_PER_SEARCH = 4
SCOPE = "suggestions_then_branch_cards"
CATEGORY_SCOPE = "category_then_branch_cards"
CHOCOLATE_QUERY = "категория шоколада"
CHOCOLATE_PATH = "/catalog/product/konditerskie_izdeliya/shokolad/"
SNACKS_PATH = "/catalog/product/sneki/"
PRODUCTS_QUERY = "категория продукты"
PRODUCTS_PATH = "/catalog/product/"
SOFT_DRINKS_QUERY = "категория безалкогольные напитки"
SOFT_DRINKS_PATH = "/catalog/voda_i_soki/"
CATEGORY_PATHS = {CHOCOLATE_QUERY: CHOCOLATE_PATH, "категория снеки": SNACKS_PATH,
                  PRODUCTS_QUERY: PRODUCTS_PATH, SOFT_DRINKS_QUERY: SOFT_DRINKS_PATH}
CATEGORY_HEADINGS = {SNACKS_PATH: "снеки", PRODUCTS_PATH: "продукты",
                     SOFT_DRINKS_PATH: "безалкогольные напитки"}
ACCESS_STOPS = {"needs_login","http_forbidden","rate_limited"}
PUBLISHED_AVAILABILITY = {"InStock":"in_stock", "OutOfStock":"out_of_stock", "LimitedAvailability":"limited"}


class AmwineReadError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def failure_code(error):
    if isinstance(error,AmwineReadError):
        return error.code
    if isinstance(error,httpx.HTTPStatusError):
        known = {401:"needs_login",403:"http_forbidden",429:"rate_limited"}.get(error.response.status_code)
        if known:
            return known
        if "retry-after" in error.response.headers:
            return "rate_limited"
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


async def select_branch(client, store, internal_id):
    response = await client.post(BASE+"/local/templates/design2025/ajax/shop/remember.php",data={"id":store.id})
    response.raise_for_status()
    home = await client.get(BASE+"/")
    home.raise_for_status()
    require_selected(home.text,store,internal_id)
    return home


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


class ListingPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = []
        self.card = None
        self.article_depth = 0
        self.metadata = []
        self.read_metadata = False
        self.headings = []
        self.heading = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag=="h1":
            self.heading = []
        if tag=="script" and attrs.get("id")=="catalog-listing-initial-data":
            self.read_metadata = True
        if tag=="article":
            self.article_depth += 1
            article,index_id = attrs.get("data-article"),attrs.get("data-id")
            if article is not None:
                if not index_id or not index_id.strip() or self.card is not None:
                    raise AmwineReadError("schema_changed")
                self.card = (self.article_depth,article.strip() or None,index_id.strip(),set())
        if tag=="a" and self.card is not None and (path := card_path(attrs.get("href"))):
            self.card[3].add(path)

    def handle_endtag(self, tag):
        if tag=="h1" and self.heading is not None:
            self.headings.append(clean(" ".join(self.heading)).casefold())
            self.heading = None
        if tag=="script":
            self.read_metadata = False
        if tag=="article":
            if self.card is not None and self.card[0]==self.article_depth:
                _,article,index_id,paths = self.card
                if not index_id or len(paths)!=1:
                    raise AmwineReadError("schema_changed")
                self.cards.append(dict(id=index_id,article=article,path=next(iter(paths))))
                self.card = None
            self.article_depth -= 1

    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)
        if self.read_metadata:
            self.metadata.append(data)


def listing_rows(html, expected_heading=None):
    page = ListingPage()
    page.feed(html)
    if expected_heading is not None and (page.heading is not None or page.headings != [expected_heading]):
        raise AmwineReadError("category_context_unverified")
    if page.card is not None or not page.metadata:
        raise AmwineReadError("schema_changed")
    meta = json.loads("".join(page.metadata))
    listing = meta.get("listing") if isinstance(meta,dict) else None
    total = listing.get("productsTotalCount") if isinstance(listing,dict) else None
    if type(total) is not int or total<0 or (not page.cards and total):
        raise AmwineReadError("schema_changed")
    return page.cards,total


def published_availability(terms):
    marker = terms.get("availability") if isinstance(terms,dict) else None
    if not isinstance(marker,str):
        return "unknown"
    for prefix in ("https://schema.org/", "http://schema.org/"):
        if marker.startswith(prefix):
            marker = marker.removeprefix(prefix)
            break
    return PUBLISHED_AVAILABILITY.get(marker,"unknown")


def native_offer(name, terms, observation, candidate, store, *, category=None, query=None):
    if not isinstance(terms,dict) or terms.get("priceCurrency")!="RUB":
        return None
    raw = terms.get("price")
    if not (type(raw) in (int,float) or isinstance(raw,str) and re.fullmatch(r"\d+(?:[.,]\d+)?",raw.strip())):
        return None
    value = number(raw)
    if not value or value<=0 or not math.isfinite(value):
        return None
    amount,unit = amount_from_name(name)
    unavailable = observation["published_availability"]=="out_of_stock"
    url = observation["url"]
    read = {"scope":"branch_product_card","retailer_article":observation["retailer_article"]}
    if category:
        read.update(scope="published_category",category_path=category,match_query=query.casefold().strip())
    return finalize_offer(Offer(id=f"{store.id}:{candidate['id']}",catalog_product_id=candidate["id"],
        source="amwine",name=name,url=url,price_rub=value,amount=amount,amount_unit=unit,store=store,
        store_context_verified=True,catalog_context_verified=True,fulfillment="pickup",observed_at=observation["observed_at"],
        availability="unavailable" if unavailable else "unknown",
        nutrition=Nutrition(**observation.get("nutrition",{})),
        metrics={"catalog_read":read},
        evidence_urls=[SELECTOR,url],warnings=["Цена карточки выбранного магазина. Физический остаток неизвестен."]))


def native_product_name(product, article):
    title = product.get("name")
    name = clean(title) if isinstance(title, str) else ""
    if not name or str(product.get("sku"))!=article:
        raise AmwineReadError("product_context_unverified")
    return name


def published_article(product):
    value = product.get("sku")
    if type(value) is int:
        return str(value) if value > 0 else None
    if isinstance(value,str) and value == value.strip() and value and value.casefold() not in ("0","none","null"):
        return value
    return None


def native_photo_candidate(product, name):
    raw_image = None if assorted_product(name) else product.get("image")
    for candidate_image in raw_image if isinstance(raw_image,list) else [raw_image]:
        if isinstance(candidate_image,dict):
            candidate_image = candidate_image.get("url")
        if isinstance(candidate_image,str):
            source_url = BASE+candidate_image if candidate_image.startswith("/upload/") else candidate_image
            if candidate_url := image_url("amwine",source_url):
                return candidate_url
    return None


def native_card(product, candidate, store, internal_id, url, *, html=None, category=None, query=None):
    name = native_product_name(product,candidate["article"])
    terms = product.get("offers")
    observation = dict(retailer_article=candidate["article"],native_product_id=candidate["id"],name=name,
        store_id=store.id,am_internal_id=internal_id,url=url,observed_at=now(),
        published_availability=published_availability(terms),nutrition_basis="unknown",
        nutrition_status="not_read",physical_stock_verified=False)
    if html is not None and not assorted_product(name):
        from .amwine_nutrition import published_nutrition

        label = published_nutrition(html)
        observation.update(amwine_nutrition_record(label.model_dump() if label else None,
                                                   url,observation["observed_at"]))
    if candidate_url := native_photo_candidate(product,name):
        observation["photo_candidate"] = candidate_url
    return observation,native_offer(name,terms,observation,candidate,store,category=category,query=query)


def read_exact_card(page, candidate, store, internal_id, url, *, category, query, taken_articles):
    path = card_path(str(page.url))
    if page.status_code in {404,410} and path == candidate["path"]:
        return "card_missing"
    page.raise_for_status()
    if path != candidate["path"]:
        raise AmwineReadError("product_context_unverified")
    require_selected(page.text,store,internal_id)
    if candidate["article"] is None:
        # A native index ID locates the card. Only the publisher's SKU can identify its article.
        try:
            product = product_from_html(page.text)
        except AmwineReadError:
            return "card_article_not_published"
        article = published_article(product)
        name = product.get("name")
        if article is None or not isinstance(name,str) or not clean(name):
            return "card_article_not_published"
        if article in taken_articles:
            return "card_article_conflict"
        candidate = candidate | {"article":article}
    else:
        product = product_from_html(page.text)
    return native_card(product,candidate,store,internal_id,url,html=page.text,category=category,query=query)


async def verify_card_photos(client, observations, priced):
    # Optional media must not take requests away from listing or price reads.
    budget = current_budget.get()
    if not budget or budget.remaining() <= 0:
        return
    urls = Counter(card["photo_candidate"] for card in observations if card.get("photo_candidate"))
    try:
        async with asyncio.timeout(4):
            requested = 0
            for card in observations:
                url = card.get("photo_candidate")
                if not url or urls[url] != 1:
                    continue
                if requested == CARDS_PER_BATCH or budget.remaining() <= 0:
                    break
                requested += 1
                photo = await verify_photo(client,"amwine",url)
                if photo["state"] == "working":
                    card["photo"] = photo
    except (TimeoutError,httpx.TimeoutException,BudgetExceeded):
        pass
    with_photos = {card["retailer_article"]:card for card in observations if card.get("photo")}
    digests = Counter(card["photo"]["sha256"] for card in with_photos.values())
    for offer in priced:
        card = with_photos.get(offer.metrics["catalog_read"]["retailer_article"])
        if card and digests[card["photo"]["sha256"]] == 1:
            photo = card["photo"]
            attach_photo(offer,offer.catalog_product_id,card["name"],[photo["url"]],card["observed_at"])
            if binding := offer.metrics.get("product_photo"):
                binding["verification"] = photo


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
        checkpoint = dict(source=self.id,query=req.query,sales_channel="direct",scope=SCOPE,store=store.model_dump(),
            am_internal_id=internal_id,am_candidates=None,am_manifest_day=None,offset=0,next_offset=0,
            total_index_hits=None,pages_read=0,product_ids=[],unresolved_product_ids=[],unresolved_reasons={})
        if category := CATEGORY_PATHS.get(req.query.casefold().strip()):
            checkpoint.update(scope=CATEGORY_SCOPE,am_category=category,am_listing_rows=[],
                              am_listing_next_page=1,am_listing_total=None,am_listing_boundary=[])
        return checkpoint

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

    async def listing_page(self, client, store, internal_id, category, number):
        if category not in CATEGORY_PATHS.values():
            raise AmwineReadError("category_context_unverified")
        response = await client.get(BASE+category,params={"page":number} if number>1 else None)
        response.raise_for_status()
        published = urlparse(str(response.url))
        page = parse_qs(published.query).get("page",["1"])
        if card_path(str(response.url))!=category or page!=[str(number)]:
            raise AmwineReadError("category_context_unverified")
        require_selected(response.text,store,internal_id)
        heading = CATEGORY_HEADINGS.get(category)
        if heading and number>1:
            heading = f"{heading}. страница {number}"
        return listing_rows(response.text,heading)

    async def read_listing(self, client, store, internal_id, checkpoint, max_pages):
        category = checkpoint["am_category"]
        if CATEGORY_PATHS.get(checkpoint["query"].casefold().strip())!=category:
            raise AmwineReadError("category_context_unverified")
        rows = list(checkpoint["am_listing_rows"])
        total = checkpoint["am_listing_total"]
        first_page = checkpoint["am_listing_next_page"]
        verify_head = category in CATEGORY_HEADINGS
        head = checkpoint.get("am_listing_head")
        offset = len(rows)
        seen_articles = {r["article"] for r in rows if r["article"] is not None}
        seen_ids = {r["id"] for r in rows}
        seen_paths = {r["path"] for r in rows}
        unbound_paths = {r["path"] for r in rows if r["article"] is None}
        if first_page>1:
            if verify_head and not isinstance(head,list):
                raise AmwineReadError("category_context_unverified")
            boundary,count = await self.listing_page(client,store,internal_id,category,first_page-1)
            if boundary!=checkpoint["am_listing_boundary"] or count!=total:
                raise AmwineReadError("page_changed")
        for number in range(first_page,first_page+max_pages):
            page,count = await self.listing_page(client,store,internal_id,category,number)
            article_values = [r["article"] for r in page if r["article"] is not None]
            articles = set(article_values)
            ids = {r["id"] for r in page}
            paths = Counter(r["path"] for r in page)
            page_unbound = {r["path"] for r in page if r["article"] is None}
            if ((total is not None and count!=total) or seen_articles.intersection(articles)
                    or seen_ids.intersection(ids) or len(articles)!=len(article_values) or len(ids)!=len(page)
                    or unbound_paths.intersection(paths) or page_unbound.intersection(seen_paths)
                    or any(paths[path]!=1 for path in page_unbound)
                    or len(rows)+len(page)>count):
                raise AmwineReadError("page_changed" if rows else "schema_changed")
            complete = len(rows)+len(page)==count
            if verify_head:
                if number==1:
                    head = page
                if complete:
                    rechecked,head_count = await self.listing_page(client,store,internal_id,category,1)
                    if rechecked!=head or head_count!=count:
                        raise AmwineReadError("page_changed")
                checkpoint["am_listing_head"] = head
            total = count
            rows.extend(page)
            seen_articles.update(articles)
            seen_ids.update(ids)
            seen_paths.update(paths)
            unbound_paths.update(page_unbound)
            stamp = time.time()
            slots = dict(rows_read=len(rows),rows_without_article=len(rows)-len(seen_articles),reported_rows=total)
            checkpoint.update(am_listing_rows=rows,am_listing_total=total,am_listing_boundary=page,
                am_listing_next_page=None if complete else number+1,
                am_manifest_day=checkpoint["am_manifest_day"] or observation_day(stamp),
                am_listing_batch=dict(offset=offset,next_offset=None if complete else len(rows),
                    total=total,complete=complete,ids=[r["article"] for r in rows[offset:] if r["article"] is not None],
                    pages_read=number-first_page+1,observed_at=stamp,amwine_listing_slots=slots))
            if complete:
                checkpoint.update(am_candidates=rows,total_index_hits=total,am_returned_candidates=total)
                return rows
        return None

    async def read_branch(self, req, store, internal_id, state, limit, listing_pages):
        checkpoint = self.checkpoint(req,store,internal_id) if state is None else dict(state)
        checkpoint.pop("am_listing_batch",None)
        category = checkpoint.get("am_category")
        offset = checkpoint["next_offset"]
        candidates = checkpoint["am_candidates"]
        processed,priced,observations,gaps = [],[],[],{}
        article_failures = dict(checkpoint.get("am_article_resolution_failures") or {})
        attempted = 0
        stop = None
        try:
            budget = current_budget.get()
            if budget and budget.remaining()<3:
                # Selection requires two reads before discovery or a product card.
                raise BudgetExceeded
            async with BudgetClient(timeout=12,follow_redirects=True) as client:
                home = await select_branch(client,store,internal_id)
                if candidates is None:
                    if category:
                        candidates = await self.read_listing(client,store,internal_id,checkpoint,listing_pages)
                    else:
                        candidates,count = await self.candidates(client,home.text,store,req)
                        checkpoint.update(am_candidates=candidates,total_index_hits=len(candidates),
                                          am_manifest_day=observation_day(time.time()),am_returned_candidates=count)
                if candidates is not None:
                    candidates = list(candidates)
                    checkpoint["am_candidates"] = candidates
                taken_articles = {item["article"] for item in candidates or [] if item["article"] is not None}
                for position,candidate in enumerate((candidates or [])[offset:offset+limit],offset):
                    path = candidate["path"]
                    if card_path(path)!=path:
                        raise AmwineReadError("product_context_unverified")
                    url = BASE+path
                    page = await client.get(url)
                    article = candidate["article"]
                    observed = read_exact_card(page,candidate,store,internal_id,url,category=category,query=req.query,
                                               taken_articles=taken_articles)
                    attempted += 1
                    if isinstance(observed,str):
                        if article is None:
                            article_failures[candidate["id"]] = observed
                            continue
                        gaps[article] = observed
                    else:
                        observation,offer = observed
                        if article is None:
                            article = observation["retailer_article"]
                            candidates[position] = candidate | {"article":article}
                            taken_articles.add(article)
                        observations.append(observation)
                        if offer is None:
                            gaps[article] = "numeric_price_missing"
                        else:
                            priced.append(offer)
                    processed.append(article)
                await verify_card_photos(client,observations,priced)
        except BudgetExceeded:
            stop = "request_budget"
        except (ValueError,KeyError,TypeError,httpx.HTTPError) as error:
            stop = failure_code(error)

        end = offset+attempted
        finished = candidates is not None and end==len(candidates) and not stop
        if category and candidates is not None:
            checkpoint.update(am_article_resolution_failures=article_failures,
                am_card_slots=dict(rows_read=end,rows_without_article=len(article_failures),reported_rows=len(candidates)))
        checkpoint.update(store=store.model_dump(),offset=offset,next_offset=None if finished else end,
            pages_read=attempted,product_ids=processed,unresolved_product_ids=sorted(gaps),
            unresolved_reasons=gaps,stop_reason=None if stop=="request_budget" else stop,read_at=time.time())
        visible = [offer for offer in priced if relevance(offer,req)]
        stale = sum(reason=="card_missing" for reason in gaps.values())
        verified_cards = len(observations)
        listed = checkpoint.get("am_listing_rows",[])
        branch = dict(store_id=store.id,address=store.address,offers=len(visible),checked_cards=attempted,
            stale_cards=stale,verified_product_cards=verified_cards,reason=stop,
            candidate_rows=checkpoint.get("am_returned_candidates"),saved_candidates=checkpoint["total_index_hits"],
            listed_skus=sum(item["article"] is not None for item in listed) if category else None,
            listed_card_rows=len(listed) if category else None,
            unresolved_article_slots=len(article_failures) if category else None,
            declared_category_skus=checkpoint.get("am_listing_total"),
            state="offers" if visible else "unavailable" if (stop and stop!="request_budget" or gaps or article_failures) else
                  "no_matches" if finished else "not_checked")
        evidence = dict(branches=[branch],pagination=[checkpoint],card_observations=observations,stop_reason=stop,
                        verified_branch_count=int(verified_cards>0),
                        failure_scope="source" if stop in ACCESS_STOPS else "branch" if stop else None)
        if category and stop=="page_changed":
            evidence["pagination_restart_store_id"] = store.id
        return SourceResult(source=self.id,status="partial",error_code=stop,offers=visible,
            catalog_price_evidence=priced,stores=[store],truncated=True,read_method="api",browser_evidence=evidence)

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
            return await self.read_branch(req,store,internal_id,state,CARDS_PER_BATCH*max_pages,max_pages)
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
        offers,priced,branches,pagination,observations = [],[],[],[],[]
        stop = None
        # Each branch uses its own anonymous session.
        for store,internal_id in stores:
            if stop:
                checkpoint = self.checkpoint(req,store,internal_id)
                checkpoint["stop_reason"] = None if stop=="request_budget" else stop
                pagination.append(checkpoint)
                branches.append(dict(store_id=store.id,address=store.address,state="not_checked",reason=stop))
                continue
            result = await self.read_branch(req,store,internal_id,None,min(req.per_source_limit,CARDS_PER_BATCH),
                                            LISTING_PAGES_PER_SEARCH)
            offers.extend(result.offers)
            priced.extend(result.catalog_price_evidence)
            branches.extend(result.browser_evidence["branches"])
            pagination.extend(result.browser_evidence["pagination"])
            observations.extend(result.browser_evidence["card_observations"])
            if result.error_code in ACCESS_STOPS | {"request_budget"}:
                stop = result.error_code
        scope_description = ("Официальный раздел каталога и карточки выбранных филиалов."
                             if req.query.casefold().strip() in CATEGORY_PATHS else
                             "Карточки выбранных филиалов из ограниченной выдачи подсказок.")
        return SourceResult(source=self.id,status="partial" if stores else "unsupported_region",error_code=stop,
            offers=offers,catalog_price_evidence=priced,stores=[s for s,_ in stores],truncated=True,
            read_method="api",browser_evidence=dict(branches=branches,pagination=pagination,stop_reason=stop,
                card_observations=observations,
                scanned_store_count=sum(b["state"]!="not_checked" for b in branches),
                verified_branch_count=sum(bool(b.get("verified_product_cards")) for b in branches)),
            message=scope_description+" Глубина всего ассортимента филиалов неизвестна.")
