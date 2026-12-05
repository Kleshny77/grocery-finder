"""Public Fix Price pickup catalog, keyword search and Moscow store directory.

The native Nuxt client obtains an anonymous X-Key via auth/check before
product/search. This is a disposable session, never a user/account token.
The native shop selector uses x-pfm and x-delivery-type=store:<pfm>.
Each branch has an isolated session and a fresh store-card readback.
"""
from __future__ import annotations

import math
import re
import time

import httpx
from .budget import BudgetClient, BudgetExceeded, current_budget

from .models import Nutrition, Offer, SearchRequest, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number, nutrition_from_text


BASE = "https://api.fix-price.com/buyer/v1"
ACCESS_STOPS = {401:"needs_login", 403:"http_forbidden", 429:"rate_limited"}
ACCESS_REASONS = frozenset(ACCESS_STOPS.values())
CATALOG_STOPS = ACCESS_REASONS|{"request_budget"}
DAIRY_QUERY = "категория молочных продуктов"
DAIRY_CATEGORY = "produkty-i-napitki/molochnye-produkty"
FOOD_CATEGORY_ID = 2004
FOOD_ROOT = "produkty-i-napitki"
CARD_PRICE_CATEGORY_ID = 2528
# Verified card paths can use a collection label even when the item is published in a food leaf.
CARD_COLLECTIONS = {
    FOOD_CATEGORY_ID: (FOOD_ROOT,None),
    CARD_PRICE_CATEGORY_ID: ("spets-tsena-po-karte",None),
    2794: ("spets-tsena-kz-po-karte",None),
    2783: ("spets-tsena-po-karte/produkty-i-napitki-spets-tsena",CARD_PRICE_CATEGORY_ID),
    2939: ("aziatskie-khity/napitki-azia",2922),
}
CATEGORY_ALIASES = {DAIRY_QUERY.split(" ",1)[1]:DAIRY_CATEGORY.rsplit("/",1)[-1],
                    "кондитерских изделий":"konditerskie-izdeliya"}
EXCLUDED_FOOD_LEAVES = frozenset({"alkogolnaya-produktsiya", "bady"})


class CatalogReadError(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def product_key(row):
    if not isinstance(row, dict):
        raise CatalogReadError("invalid_search_page")
    product, variant = row.get("id"), row.get("variantId")
    if type(product) not in (str,int) or not re.fullmatch(r"[0-9]+", str(product)):
        raise CatalogReadError("invalid_search_page")
    if variant in (None,"",0,"0"):
        return str(product)
    if type(variant) not in (str,int) or not re.fullmatch(r"[0-9]+", str(variant)):
        raise CatalogReadError("invalid_search_page")
    return f"{product}:{variant}"


def category_selector(query):
    words = clean(query).casefold().split(maxsplit=1)
    if not words or words[0]!="категория":
        return None
    name = words[1] if len(words)==2 else ""
    return CATEGORY_ALIASES.get(name,name)


def food_menu_categories(groups):
    roots = [row for row in groups if isinstance(row,dict) and row.get("id")==FOOD_CATEGORY_ID] if isinstance(groups,list) else []
    if len(roots)!=1 or roots[0].get("url",FOOD_ROOT)!=FOOD_ROOT or not isinstance(roots[0].get("items"),list):
        raise CatalogReadError("category_context_unverified")
    leaves = []
    known_ids, known_paths = {FOOD_CATEGORY_ID}, {FOOD_ROOT}
    pending = [(FOOD_CATEGORY_ID,FOOD_ROOT,row) for row in roots[0]["items"]]
    while pending:
        parent_id,parent_path,row = pending.pop()
        if not isinstance(row,dict):
            raise CatalogReadError("category_context_unverified")
        if row.get("adult"):
            continue
        ident,path,title = row.get("id"),row.get("url"),clean(row.get("title"))
        children = row.get("items")
        children = [] if children is None else children
        if (type(ident) is not int or ident<=0 or ident in known_ids or not title
                or not isinstance(path,str) or not re.fullmatch(re.escape(parent_path)+r"/[a-z0-9-]+",path)
                or row.get("parentId",parent_id)!=parent_id or path in known_paths
                or not isinstance(children,list)):
            raise CatalogReadError("category_context_unverified")
        known_ids.add(ident)
        known_paths.add(path)
        if path.rsplit("/",1)[-1] in EXCLUDED_FOOD_LEAVES:
            continue
        if children:
            pending.extend((ident,path,child) for child in children)
        else:
            leaves.append(dict(id=ident,path=path,title=title,parent_id=parent_id))
    return sorted(leaves,key=lambda row:row["id"])


def select_food_category(leaves, name):
    matches = [row for row in leaves if name in (row["title"].casefold(),row["path"].rsplit("/",1)[-1],row["path"])]
    if len(matches)!=1:
        raise CatalogReadError("category_context_unverified")
    return matches[0]


def product_in_category(row, category_path, category_id, parent_id, food_leaves=()):
    category = row.get("category") if isinstance(row,dict) else None
    if not isinstance(category,dict) or not isinstance(row.get("url"),str):
        return False
    parent, url = category.get("parentCategory"), row["url"]
    if category_path==FOOD_ROOT and category_id==FOOD_CATEGORY_ID and parent_id is None:
        native_id = category.get("id")
        if type(native_id) is not int:
            return False
        leaf = next((leaf for leaf in food_leaves if leaf["id"]==native_id),None)
        publication = (leaf["path"],leaf["parent_id"]) if leaf else CARD_COLLECTIONS.get(native_id)
        if publication is None:
            return False
        group, expected_parent = publication
        correct_parent = (parent is None if expected_parent is None else isinstance(parent,dict)
                          and type(parent.get("id")) is int and parent["id"]==expected_parent)
        ident = row.get("id")
        # Root reconciliations proved these native card routes, including root-only rows.
        return bool(correct_parent and type(ident) in (str,int) and re.fullmatch(r"[0-9]+",str(ident))
                    and re.fullmatch(re.escape(group)+rf"/p-{re.escape(str(ident))}-[a-z0-9_-]+/?",url))
    if category.get("id")==category_id:
        return isinstance(parent,dict) and parent.get("id")==parent_id and url.startswith(category_path+"/")
    native_id = category.get("id")
    collection = CARD_COLLECTIONS.get(native_id) if type(native_id) is int else None
    if collection is None:
        return False
    group, expected_parent = collection
    correct_parent = (parent is None if expected_parent is None else isinstance(parent,dict) and parent.get("id")==expected_parent)
    product = re.escape(str(row.get("id","")))
    return bool(correct_parent and re.fullmatch(rf"{group}/p-{product}-[^/?#]+/?",url))


def count_header(response):
    count = response.headers.get("x-count", "").strip()
    return int(count) if re.fullmatch(r"[0-9]{1,9}",count) else None


def category_stock(row, key, checkpoint, observed):
    published = row.get("inStock")
    variants = row.get("variantCount")
    age_marker = row.get("adult")
    known = (type(published) is int and published>=0 and ":" in key and row.get("active") is True
             and row.get("forbidden") is not True)
    return dict(retailer_article=key,category_id=checkpoint["fp_category_id"],store_id=checkpoint["store"]["id"],
                fp_pfm=checkpoint["fp_pfm"],observed_at=observed,catalog_quantity=published if known else None,
                # Zero on a listing row can coexist with selectable variants.
                published_availability="in_stock" if known and published>0 else "unknown",
                declared_variant_count=variants if type(variants) is int and variants>=0 else None,
                publisher_age_marker=age_marker if type(age_marker) is bool else None,
                native_category_id=row["category"]["id"],
                nutrition_status="not_read",physical_stock_verified=False)


def product_nutrition(data):
    raw = data.get("extraDescriptions")
    descriptions = [item for item in raw if isinstance(item,dict)] if isinstance(raw,list) else []
    labelled = nutrition_from_text(" ".join(clean(item.get("value")) for item in descriptions
                                            if item.get("alias")=="nutritionalValue"))
    for item in descriptions:
        value = item.get("value")
        if item.get("alias") == "nutritionalValueSeparated" and isinstance(value, dict):
            label = clean(value.get("description"))
            basis = "100ml" if re.search(r"100\s*(?:мл|ml)", label, re.I) else "100g" if re.search(r"100\s*(?:г|g)", label, re.I) else "unknown"
            # The structured energy field has no unit; require the text label.
            fields = {"kcal": None}
            fields.update({key: number(value.get(source)) for key, source in
                           (("protein", "protein"), ("fat", "fats"), ("carbs", "carbohydrates"), ("fiber", "fiber"))})
            compatible = basis in {"100g", "100ml"} and labelled.basis == basis
            conflict = any(v is not None and (v < 0 or
                (getattr(labelled, key) is not None and not math.isclose(v, getattr(labelled, key))))
                for key, v in fields.items())
            supplemented = {}
            if compatible and not conflict:
                supplemented = {key: getattr(labelled, key) for key, v in fields.items()
                                if v is None and getattr(labelled, key) is not None}
                fields.update(supplemented)
            evidence = clean(" ".join((label, labelled.evidence or ""))) if supplemented else label
            return Nutrition(basis=basis, evidence=evidence,
                ranges={key: bounds for key, bounds in labelled.ranges.items() if key in supplemented},
                **{k: v for k, v in fields.items() if v is not None and v >= 0})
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

    def _checkpoint(self, req, store, pfm):
        return dict(source=self.id,query=req.query,sales_channel="direct",scope="search_results",
                    store=store.model_dump(),fp_pfm=pfm,fp_page_size=min(40,req.per_source_limit),
                    fp_next_page=1,fp_boundary=[],fp_seen=[],offset=0,next_offset=0,
                    total_index_hits=None,pages_read=0,product_ids=[],unresolved_product_ids=[],
                    unresolved_reasons={},read_at=time.time())

    async def _category_checkpoint(self, client, req, store, pfm, state, selector):
        groups = (await self._read(client,"GET","/category/menu")).json()
        leaves = food_menu_categories(groups)
        native_root = next(row for row in groups if isinstance(row,dict) and row.get("id")==FOOD_CATEGORY_ID)
        root_title = clean(native_root.get("title"))
        root_requested = selector==FOOD_ROOT or bool(root_title and selector==root_title.casefold())
        if root_requested:
            if not root_title or native_root.get("parentId") is not None:
                raise CatalogReadError("category_context_unverified")
            selected = dict(id=FOOD_CATEGORY_ID,path=FOOD_ROOT,title=root_title,parent_id=None)
            if state:
                previous_menu = state.get("fp_menu")
                if previous_menu is not None and not isinstance(previous_menu,dict):
                    raise CatalogReadError("category_context_unverified")
                previous_root = (previous_menu or {}).get("root")
                fresh_start = (previous_menu is None and state.get("offset")==state.get("next_offset")==0
                               and state.get("pages_read")==0 and state.get("fp_next_page")==1
                               and all(state.get(key)==[] for key in ("product_ids","fp_seen","fp_boundary","fp_head")))
                head = state.get("fp_head")
                if (state.get("fp_category_kind")!="food_root" or not fresh_start and
                        (not isinstance(previous_root,dict) or previous_root.get("id")!=FOOD_CATEGORY_ID
                         or previous_root.get("path")!=FOOD_ROOT)
                        or not isinstance(head,list) or head!=state.get("fp_seen",[])[:state["fp_page_size"]]
                        or state.get("fp_head_verified") is not False):
                    raise CatalogReadError("category_context_unverified")
        else:
            if state and state.get("fp_category_kind") is not None:
                raise CatalogReadError("category_context_unverified")
            selected = select_food_category(leaves,selector)
        if state and (state.get("fp_category")!=selected["path"] or state.get("fp_category_id")!=selected["id"]
                      or state.get("fp_category_parent_id",FOOD_CATEGORY_ID)!=selected["parent_id"]):
            raise CatalogReadError("category_context_unverified")
        if state and (previous := state.get("fp_menu")):
            if {(row["id"],row["path"]) for row in previous["categories"]}!={(row["id"],row["path"]) for row in leaves}:
                raise CatalogReadError("page_changed")
        checkpoint = dict(state) if state else self._checkpoint(req,store,pfm)
        if state is None:
            checkpoint["fp_page_size"] = min(29,req.per_source_limit)
        checkpoint.update(scope="published_product_category",fp_category=selected["path"],fp_category_id=selected["id"],
                          fp_category_parent_id=selected["parent_id"],
                          fp_menu=dict(observed_at=now(),categories=leaves))
        if root_requested:
            checkpoint.update(fp_category_kind="food_root",fp_head=list(state["fp_head"]) if state else [],
                              fp_head_verified=False)
            checkpoint["fp_menu"]["root"] = {key:selected[key] for key in ("id","path","title")}
        return checkpoint

    async def _search_page(self, client, query, page, size, category=None, category_id=None, parent_id=None, food_leaves=()):
        params = dict(page=page,sort="min",limit=size)
        if category:
            response = await self._read(client,"POST","/product/in/"+category,params=params,
                json=dict(category=category,brand=[],badge=[],price=[],isDividedPrice=False,isSpecialPrice=False))
            products = response.json()
            if not isinstance(products,list) or not all(product_in_category(row,category,category_id,parent_id,food_leaves) for row in products):
                raise CatalogReadError("category_context_unverified")
        else:
            response = await self._read(client,"POST","/product/search",params=dict(params,autocomplete=0),
                json={"searchText":query,"filter":{"brand":[],"price":[]}})
            data = response.json()
            if not isinstance(data,dict):
                raise CatalogReadError("invalid_search_page")
            if data.get("zeroQueries") is True:
                raise CatalogReadError("no_keyword_results")
            products = data.get("products")
        if not isinstance(products,list) or len(products)>size:
            raise CatalogReadError("invalid_search_page")
        keys = [product_key(row) for row in products]
        if len(set(keys))!=len(keys):
            raise CatalogReadError("overlapping_page")
        return products,keys,count_header(response)

    def _offer(self, product, key, store, observed, category=None, category_id=None, query=None):
        raw_price = product.get("price")
        if not (type(raw_price) in (int,float) or isinstance(raw_price,str)
                and re.fullmatch(r"[0-9]+(?:[.,][0-9]+)?",raw_price.strip())):
            return None
        price = number(raw_price)
        url = str(product.get("url") or "")
        if (not price or price<=0 or not math.isfinite(price) or product.get("forbidden") is True
                or product.get("active") is False or not (category or url.startswith("produkty-i-napitki/"))):
            return None
        ident,_,variant = key.partition(":")
        note = ("Цена каталога выбранного магазина Fix Price. Физический остаток неизвестен."
                if store else "Региональная цена Москвы. Магазин товара и доставка по адресу не подтверждены.")
        read = dict(scope="branch_keyword_search" if store else "city_keyword_search",
                    declared_variant_count=product.get("variantCount") if type(product.get("variantCount")) is int else None)
        route = "/product/search"
        if category:
            route = "/product/in/"+category
            read.update(scope="published_category",category_path=category,category_id=category_id,
                        native_category_id=product["category"]["id"],match_query=query.casefold().strip())
        return finalize_offer(Offer(id=key,catalog_product_id=ident,source=self.id,
            package_revision=f"fixprice-variant:{variant}" if variant else None,
            name=clean(product.get("title")),price_rub=price,url="https://fix-price.com/catalog/"+url,
            observed_at=observed,store=store,store_context_verified=bool(store),
            price_context_method="store_card_and_native_store_headers" if store else None,
            fulfillment="pickup" if store else "catalog",
            evidence_urls=[BASE+route,BASE+("/store/"+store.id if store else "/location/city/3")],
            warnings=[note],metrics={"catalog_read":read}))

    async def _label(self, client, offer, details):
        path = "/product/"+offer.catalog_product_id
        if path not in details:
            details[path] = ((await self._read(client,"GET",path)).json(),now())
        detail,stamp = details[path]
        if not isinstance(detail,dict) or str(detail.get("id"))!=offer.catalog_product_id:
            return
        read = offer.metrics["catalog_read"]
        _,_,variant = offer.id.partition(":")
        variants = detail.get("variants")
        rows = variants if isinstance(variants,list) else []
        same_title = clean(detail.get("title"))==offer.name
        assortment = bool(re.search(r"ассортимент|\bвкусы\b", offer.name.casefold()))
        declared_count = read.get("declared_variant_count")
        if variant:
            exact = [row for row in rows if isinstance(row,dict) and str(row.get("id"))==variant]
            if len(exact)!=1:
                return
            label = exact[0]
            # The parent label can identify the package only when both reads show a sole variant.
            if not label.get("extraDescriptions") and len(rows)==declared_count==1 and same_title and not assortment:
                label = detail
        else:
            if not same_title:
                return
            label = detail if not assortment and (declared_count or 0)<=1 and len(rows)<=1 else {}
        read["variants"] = variant_observations(detail,stamp)
        offer.nutrition = product_nutrition(label)
        if offer.nutrition.basis!="unknown" and any(getattr(offer.nutrition,field) is not None
                for field in ("kcal","protein","fat","carbs","fiber")):
            read.update(nutrition_observed_at=stamp,nutrition_scope="variant" if variant else "product")
        offer.evidence_urls.append(BASE+path)

    async def _catalog(self, client, req, store=None, *, pfm=None, state=None, max_pages=None):
        from .ranking import relevance
        checkpoint = (dict(state) if state else self._checkpoint(req,store,pfm)) if store else {}
        category = checkpoint.get("fp_category")
        category_id = checkpoint.get("fp_category_id")
        category_parent = checkpoint.get("fp_category_parent_id")
        root_requested = checkpoint.get("fp_category_kind")=="food_root"
        food_leaves = checkpoint.get("fp_menu",{}).get("categories",[]) if root_requested else ()
        head = list(checkpoint.get("fp_head",[]))
        size = checkpoint.get("fp_page_size",min(40,req.per_source_limit))
        start = checkpoint.get("fp_next_page",1)
        offset = checkpoint.get("next_offset",0)
        ordered = list(checkpoint.get("fp_seen",[]))
        prior_boundary = checkpoint.get("fp_boundary",[])
        seen = set(ordered)
        total = checkpoint.get("total_index_hits")
        bound = max_pages if max_pages is not None else math.ceil(req.per_source_limit/size)
        offers,priced,stock,gaps = [],[],[],{}
        pages,finished,stop = 0,False,None
        next_page,boundary = start,prior_boundary
        try:
            if start>1:
                _,previous,reported_total = await self._search_page(client,req.query,start-1,size,category,category_id,category_parent,food_leaves)
                if previous!=prior_boundary or reported_total!=total:
                    raise CatalogReadError("page_changed")
            for page in range(start,start+bound):
                products,keys,reported_total = await self._search_page(client,req.query,page,size,category,category_id,category_parent,food_leaves)
                after = len(ordered)+len(keys)
                if ((start>1 or pages) and reported_total!=total or seen.intersection(keys)
                        or reported_total is not None and after>reported_total):
                    raise CatalogReadError("page_changed")
                reached_end = reported_total is not None and after==reported_total
                short = len(keys)<size and not reached_end
                if short and (start>1 or pages):
                    raise CatalogReadError("short_page" if reported_total is not None else "total_unreported")
                if root_requested and reached_end:
                    budget = current_budget.get()
                    if budget is not None and budget.remaining()<1:
                        raise BudgetExceeded("Лимит контрольного чтения каталога исчерпан")
                    _,checked_head,checked_total = await self._search_page(
                        client,req.query,1,size,category,category_id,category_parent,food_leaves)
                    expected_head = head if ordered else keys
                    if checked_head!=expected_head or checked_total!=reported_total:
                        raise CatalogReadError("page_changed")
                    checkpoint["fp_head_verified"] = True
                finished = reached_end
                observed = now()
                for key,product in zip(keys,products):
                    if category:
                        stock.append(category_stock(product,key,checkpoint,observed))
                    offer = self._offer(product,key,store,observed,category,category_id,req.query)
                    if offer is None:
                        path = str(product.get("url") or "")
                        if category or path.startswith("produkty-i-napitki/"):
                            gaps[key] = "price_unusable" if product.get("forbidden") is True or product.get("active") is False else "numeric_price_missing"
                        else:
                            gaps[key] = "outside_food_scope" if "/" in path.strip("/") else "category_unverified"
                        continue
                    priced.append(offer)
                    if relevance(offer,req):
                        offers.append(offer)
                total = reported_total
                seen.update(keys)
                ordered.extend(keys)
                if root_requested and page==1:
                    head = list(keys)
                    checkpoint["fp_head"] = head
                pages += 1
                next_page,boundary = page+1,keys
                if finished or short:
                    stop = ("end" if finished else "short_page" if total is not None else "total_unreported")
                    break
            else:
                stop = "search_page_limit"
        except BudgetExceeded:
            stop = "request_budget"
        except httpx.HTTPStatusError as error:
            stop = ACCESS_STOPS.get(error.response.status_code,"search_read_failed")
        except CatalogReadError as error:
            stop = error.reason
            if start>1 and stop in {"overlapping_page","no_keyword_results"}:
                stop = "page_changed"
            elif start==1 and not pages and stop=="no_keyword_results":
                pages,finished = 1,True
        except (httpx.RequestError,ValueError,TypeError):
            stop = "search_read_failed"

        read = dict(search_total=total,search_rows=len(ordered),search_pages=pages,search_complete=finished,stop_reason=stop)
        # Labels have a separate, bounded budget. They do not determine the listing position.
        details = {}
        for offer in offers[:4] if stop not in CATALOG_STOPS|{"page_changed"} else []:
            try:
                await self._label(client,offer,details)
            except BudgetExceeded:
                read["detail_stop_reason"] = "request_budget"
                break
            except httpx.HTTPStatusError as error:
                if reason := ACCESS_STOPS.get(error.response.status_code):
                    read["detail_stop_reason"] = reason
                    break
                offer.warnings.append("Этикетка КБЖУ не получена.")
            except (httpx.HTTPError,ValueError,TypeError):
                offer.warnings.append("Этикетка КБЖУ не получена.")
        if store:
            label_stop = read.get("detail_stop_reason")
            failure = stop if finished else label_stop or stop
            # A short first page can return valid prices, but cannot anchor a continuation.
            if stop!="no_keyword_results" and not (stop in {"short_page","total_unreported"} and len(boundary)<size):
                checkpoint.update(offset=offset,next_offset=None if finished else len(ordered),
                    fp_boundary=boundary,fp_seen=ordered,fp_next_page=None if finished else next_page,
                    total_index_hits=total,pages_read=pages,product_ids=ordered[offset:],
                    unresolved_product_ids=list(gaps),unresolved_reasons=gaps,read_at=time.time(),
                    fp_label_error=label_stop,
                    stop_reason=None if failure in {"search_page_limit","request_budget","end","no_keyword_results"} else failure)
                read["checkpoint"] = checkpoint
            read["priced"] = priced
            if category:
                read["category_stock_observations"] = stock
                read["category_id"] = category_id
                read["category_path"] = category
        return offers,read

    async def _shop_catalog(self, expected, pfm, req, *, state=None, max_pages=None):
        async with self.client_factory() as client:
            card = (await self._read(client,"GET","/store/"+expected.id)).json()
            if (not isinstance(card,dict) or str(card.get("id"))!=expected.id or str(card.get("pfm"))!=pfm
                    or clean(card.get("address"))!=expected.address
                    or card.get("isActive") is not True or card.get("temporarilyClosed") is True
                    or card.get("warehouse") is True or str(card.get("cityId","3"))!="3"
                    or number(card.get("latitude")) is None or number(card.get("longitude")) is None
                    or distance(expected.latitude,expected.longitude,float(card["latitude"]),float(card["longitude"]))>30):
                raise CatalogReadError("store_context_unverified")
            await self._read(client,"POST","/auth/check")
            if not client.headers.get("X-Key"):
                raise CatalogReadError("store_context_unverified")
            client.headers.update({"x-pfm":pfm,"x-delivery-type":"store:"+pfm})
            selector = category_selector(req.query)
            if selector is not None:
                state = await self._category_checkpoint(client,req,expected,pfm,state,selector)
            return await self._catalog(client,req,expected,pfm=pfm,state=state,max_pages=max_pages)

    async def continue_catalog(self, req, state, max_pages):
        try:
            store = Store.model_validate(state["store"])
            pfm = state["fp_pfm"]
            start,size,offset = state["fp_next_page"],state["fp_page_size"],state["next_offset"]
            seen,boundary = state["fp_seen"],state["fp_boundary"]
            category_requested = category_selector(req.query) is not None
            accepted_sizes = {min(29,req.per_source_limit),min(40,req.per_source_limit)} if category_requested else {min(40,req.per_source_limit)}
            if (state.get("query")!=req.query or state.get("source")!=self.id or state.get("sales_channel")!="direct"
                    or not isinstance(pfm,str) or not pfm.strip() or not pfm.isascii() or not pfm.isprintable()
                    or not re.fullmatch(r"[0-9]+",store.id)
                    or type(start) is not int or start<1 or type(size) is not int or size not in accepted_sizes
                    or not isinstance(seen,list) or not isinstance(boundary,list)
                    or type(offset) is not int or offset!=(start-1)*size or len(seen)!=offset or len(set(seen))!=offset
                    or boundary!=seen[-size:]
                    or distance(req.location.latitude,req.location.longitude,store.latitude,store.longitude)>req.location.radius_m):
                raise CatalogReadError("store_context_unverified")
            if category_requested:
                if state.get("scope")!="published_product_category":
                    raise CatalogReadError("category_context_unverified")
            elif state.get("scope")!="search_results" or state.get("fp_category") is not None:
                raise CatalogReadError("category_context_unverified")
            offers,read = await self._shop_catalog(store,pfm,req,state=state,max_pages=max_pages)
        except BudgetExceeded:
            stop = "request_budget"
        except httpx.HTTPStatusError as error:
            stop = ACCESS_STOPS.get(error.response.status_code,"search_read_failed")
        except CatalogReadError as error:
            stop = error.reason
            if stop=="page_changed":
                return SourceResult(source=self.id,status="partial",read_method="api",stores=[store],error_code=stop,
                                    browser_evidence={"pagination_restart_store_id":store.id})
        except (httpx.RequestError,ValueError,TypeError,KeyError):
            stop = "store_context_unverified"
        else:
            checkpoint = read.pop("checkpoint",None)
            prices = read.pop("priced",[])
            stock = read.pop("category_stock_observations",[])
            stop = read.get("detail_stop_reason") or read["stop_reason"]
            evidence = dict(branches=[dict(store_id=store.id,address=store.address,**read)],
                            pagination=[checkpoint] if checkpoint else [],
                            category_stock_observations=stock,
                            failure_scope="source" if stop in ACCESS_REASONS else None)
            if stop=="page_changed":
                evidence["pagination_restart_store_id"] = store.id
            return SourceResult(source=self.id,status="partial",read_method="api",stores=[store],offers=offers,
                catalog_price_evidence=prices,truncated=not read["search_complete"],browser_evidence=evidence,
                error_code=None if stop in {"end","search_page_limit","no_keyword_results"} else stop)
        return SourceResult(source=self.id,status="error",read_method="access_check",error_code=stop,
                            browser_evidence={"failure_scope":"source" if stop in ACCESS_REASONS else "branch"})

    async def search(self, req: SearchRequest) -> SourceResult:
        category_requested = category_selector(req.query) is not None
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
                    offers,priced,checked,failed,branches,pagination,stock = [],[],[],[],[],[],[]
                    truncated = False
                    stop_reason = None
                    for store in nearby:
                        branch = {"store_id":store.id, "address":store.address, "distance_m":store.distance_m}
                        branches.append(branch)
                        pfm = pfms.get(store.id)
                        if stop_reason:
                            branch.update(state="not_checked", reason=stop_reason)
                            if pfm and not category_requested:
                                checkpoint = self._checkpoint(req,store,pfm)
                                if stop_reason!="request_budget":
                                    checkpoint["stop_reason"] = stop_reason
                                pagination.append(checkpoint)
                            continue
                        try:
                            if not pfm:
                                raise ValueError("Missing store catalog code")
                            found, read = await self._shop_catalog(store,pfm,req)
                            offers.extend(found)
                            priced.extend(read.pop("priced",[]))
                            stock.extend(read.pop("category_stock_observations",[]))
                            if checkpoint := read.pop("checkpoint",None):
                                pagination.append(checkpoint)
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
                            if not category_requested:
                                pagination.append(self._checkpoint(req,store,pfm))
                        except httpx.HTTPStatusError as error:
                            stop_reason = ACCESS_STOPS.get(error.response.status_code)
                            failed.append(store.id)
                            branch.update(state="unavailable", reason=stop_reason or "store_catalog_unverified")
                            if stop_reason and not category_requested:
                                pagination.append(dict(self._checkpoint(req,store,pfm),stop_reason=stop_reason))
                        except CatalogReadError as error:
                            failed.append(store.id)
                            branch.update(state="unavailable",reason=error.reason)
                        except (httpx.HTTPError, ValueError, TypeError):
                            failed.append(store.id)
                            branch.update(state="unavailable", reason="store_catalog_unverified")
                    note = f"Каталог выбранного магазина прочитан для {len(checked)} из {len(nearby)} точек в радиусе. Остатки на полке неизвестны."
                    if failed:
                        note += " Не удалось прочитать точки: " + ", ".join(failed) + "."
                    error_code = stop_reason
                    if not checked and not error_code and category_requested:
                        error_code = next((b.get("stop_reason") or b["reason"] for b in branches
                                           if b.get("stop_reason") or b.get("reason")),None)
                    return SourceResult(source=self.id, status="partial" if checked or stop_reason else "error",
                        error_code=error_code, read_method="api" if checked else "access_check", offers=offers,
                        catalog_price_evidence=priced,
                        stores=nearby, truncated=truncated or bool(stop_reason or failed), message=note,
                        browser_evidence={"checked_store_ids": checked, "failed_store_ids": failed,
                                          "branches": branches, "pagination": pagination, "stop_reason": error_code,
                                          "category_stock_observations":stock,
                                          "failure_scope":"source" if stop_reason in ACCESS_REASONS else None,
                                          "context_method": "store_card_and_native_store_headers"})
                if category_requested:
                    return SourceResult(source=self.id,status="partial",stores=stores[:5],read_method="access_check",
                        error_code="store_context_unverified",message="В этой зоне нет подтверждённого филиала для чтения раздела каталога.")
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
