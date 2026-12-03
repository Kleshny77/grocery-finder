"""Bounded native taxonomy and product observations for one selected branch.

The saved official client's getCatalog uses this exact read route. A selected
session alone does not establish that the returned navigation belongs to that
branch. Only an explicit matching response SAP binds this observation to it.
"""
from __future__ import annotations

import asyncio
from collections import Counter
import math
import re

from .budget import Budget, BudgetExceeded, current_budget
from .models import SearchRequest, SourceResult, now
from .normalize import amount_from_name, clean
from .perekrestok import (API, Perekrestok, parse_product, product_categories, product_nutrition, product_sku, retail_availability,
                          selected_store, verify_selection)
from .preferences import sales_scope_allowed, source_policy
from .ranking import normalized_address
from .transport import NetworkBlocked


CONTAINERS = {"items", "catalogs", "sections", "categories", "children", "category"}
PUBLIC_FIELDS = {"id", "name", "title", "parentId", "isAdultContent", "hasAvailableProducts",
                 "productCount", "totalCount"}
CATEGORY_PAGE_SIZE = 48
PAGE_COUNTER_FIELDS = {"current", "firstPage", "lastPage", "perPage", "total", "totalCount", "totalItems", "itemsCount",
                       "nextPageExists", "prevPageExists", "step"}
PRICE_TERM_FIELDS = {"price", "grossPrice", "pricePerQuantum", "grossPricePerQuantum", "discountMinimumAmount",
                     "unitPriceWithConditionalDiscount"}
QUANTITY_CONDITION_FIELDS = {"discountPercent", "finalUnitPrice", "minQuantity"}


def response_shape(data):
    kinds = {type(None): "null", bool: "boolean", dict: "object", list: "array",
             str: "string", int: "number", float: "number"}
    if not isinstance(data, dict):
        return {"root_type": kinds.get(type(data), "unknown")}
    keys = sorted(key for key in data if isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key))
    return {"root_type": "object", "fields": {key: kinds.get(type(data[key]), "unknown") for key in keys[:64]},
            "fields_truncated": len(keys) > 64}


def public_tree(data):
    """Keep public taxonomy fields only; unknown schemas stay unverified."""
    visited = 0
    named_nodes = 0

    def visit(value, depth=0):
        nonlocal visited, named_nodes
        visited += 1
        if depth > 16 or visited > 10000:
            raise ValueError("catalog_tree_limit")
        if isinstance(value, list):
            return [visit(child, depth + 1) for child in value]
        if not isinstance(value, dict):
            return None
        result = {}
        for key, child in value.items():
            if key in CONTAINERS and isinstance(child, (dict, list)):
                result[key] = visit(child, depth + 1)
            elif key in PUBLIC_FIELDS:
                if child is None or type(child) is bool:
                    result[key] = child
                elif type(child) in {int, float} and math.isfinite(child):
                    result[key] = child
                elif isinstance(child, str):
                    result[key] = clean(child)[:500]
        if result.get("id") is not None and (result.get("name") or result.get("title")):
            named_nodes += 1
        return result

    tree = (visit(data) if isinstance(data, list) else
            {key: visit(value) for key, value in data.items() if key in CONTAINERS and isinstance(value, (dict, list))}
            if isinstance(data, dict) else None)
    if not named_nodes:
        raise ValueError("catalog_tree_schema_unverified")
    return tree


def response_binding(data, store, sap):
    """Reject explicit contradictions; missing response SAP means general tree."""
    if not isinstance(data, dict):
        return False
    reported = data.get("sapId")
    shop = data.get("shop")
    if isinstance(shop, dict):
        if shop.get("id") is not None and str(shop["id"]) != store.id:
            raise ValueError("catalog_tree_store_changed")
        if shop.get("address"):
            if normalized_address(shop["address"]) != normalized_address(store.address):
                raise ValueError("catalog_tree_store_changed")
        if shop.get("sapId") is not None:
            if str(shop["sapId"]) != sap:
                raise ValueError("catalog_tree_sap_changed")
            reported = shop["sapId"] if reported is None else reported
    if data.get("shopId") is not None and str(data["shopId"]) != store.id:
        raise ValueError("catalog_tree_store_changed")
    if reported is not None and str(reported) != sap:
        raise ValueError("catalog_tree_sap_changed")
    return reported is not None


def source_enabled():
    return source_policy("perekrestok")["search_allowed"] and sales_scope_allowed("perekrestok", "direct")


async def select_catalog_store(reader, store_id):
    if not re.fullmatch(r"[1-9][0-9]{0,11}", str(store_id)):
        raise ValueError("invalid_store_id")
    points = (await reader.rpc("shop/points")).get("items")
    if not isinstance(points, list):
        raise ValueError("catalog_directory_unverified")
    matches = [point for point in points if isinstance(point, dict) and str(point.get("id")) == str(store_id)]
    if len(matches) != 1:
        raise ValueError("catalog_branch_missing_or_ambiguous")
    selection = await reader.rpc("delivery/mode/pickup/" + str(store_id), "PUT")
    store = selected_store(selection, matches[0], SearchRequest(query="каталог"))
    sap = verify_selection(selection, store)
    verify_selection(await reader.rpc("user/current"), store, sap)
    return store, sap


async def read_catalog_tree(reader, store_id):
    if not source_enabled():
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    store, sap = await select_catalog_store(reader, store_id)
    data = await reader.rpc("catalog")
    observed_at = now()
    verify_selection(await reader.rpc("user/current"), store, sap)
    branch_bound = response_binding(data, store, sap)
    result = {"source": "perekrestok", "sales_channel": "direct", "status": "observed",
              "read_method": "native_browser", "transport": "headless_camoufox_api",
              "source_url": API + "catalog", "observed_at": observed_at, "context_checked_at": now(),
              "response_shape": response_shape(data),
              "selected_store": store.model_dump(), "selected_sap_id": sap, "selected_store_verified": True,
              "scope": "selected_store_catalog_tree" if branch_bound else "general_catalog_tree",
              "tree_branch_verified": branch_bound, "full_category_tree_verified": False,
              "category_product_counts_verified": False, "full_assortment_verified": False,
              "note": "Только нативная навигация. Полнота дерева и число товаров по категориям не доказаны."}
    try:
        result["tree"] = public_tree(data)
    except ValueError:
        result.update(status="partial", error_code="catalog_tree_schema_unverified", scope="catalog_response_unverified",
                      tree_branch_verified=False, tree=None)
    return result


def public_label_fields(data):
    """Diagnostic public label projection, without inferring a nutrient schema."""
    keys = {"name", "title", "label", "key", "type", "value", "unit", "text", "tabName",
            "items", "tabs", "payload", "characteristics", "values", "displayValues"}
    remaining = 400
    truncated = False

    def project(value, depth=0):
        nonlocal remaining, truncated
        remaining -= 1
        if remaining < 0 or depth > 8:
            truncated = True
            return None
        if isinstance(value, dict):
            return {key: project(child, depth + 1) for key, child in value.items() if key in keys}
        if isinstance(value, list):
            truncated |= len(value) > 20
            return [project(child, depth + 1) for child in value[:20] if remaining > 0]
        if isinstance(value, str):
            truncated |= len(value) > 300
            return clean(value)[:300]
        if value is None or type(value) is bool or type(value) in (int, float) and math.isfinite(value):
            return value
        return None

    fields = {key: project(data[key]) for key in ("labelCharacteristics", "mainCharacteristics") if key in data}
    features = data.get("features")
    if isinstance(features, list):
        # Only nutrition-labelled public features, never the whole product payload.
        pattern = r"пищев|энергет|ккал|белк|жир|углевод|клетчат|nutrition|protein|calori"
        selected = [group for group in features if isinstance(group, dict) and any(
            re.search(pattern, clean(group.get(key)), re.I) for key in ("title", "name", "key"))]
        if selected:
            fields["features"] = project(selected)
    return fields, truncated


async def read_product_detail(reader, store_id, product_id, expected_name):
    """Read one official PLU detail; session context and response binding are separate."""
    if not source_enabled():
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    if not re.fullmatch(r"[1-9][0-9]{0,13}", str(product_id)):
        raise ValueError("invalid_product_id")
    if not isinstance(expected_name, str) or not 1 <= len(expected_name) <= 500:
        raise ValueError("invalid_expected_product_name")
    expected_name = clean(expected_name)
    expected_amount = amount_from_name(expected_name)
    if expected_amount[0] is None:
        raise ValueError("expected_product_package_required")
    store, sap = await select_catalog_store(reader, store_id)
    # The official product-page consumer passes productId="plu" + the PLU,
    # distinct from the response's internal numeric product id.
    route = "catalog/product/plu" + str(product_id)
    data = await reader.rpc(route)
    observed_at = now()
    verify_selection(await reader.rpc("user/current"), store, sap)
    branch_bound = response_binding(data, store, sap)
    result = {"source": "perekrestok", "sales_channel": "direct", "status": "partial",
              "read_method": "native_browser", "transport": "headless_camoufox_api",
              "source_url": API + route, "observed_at": observed_at, "context_checked_at": now(),
              "response_shape": response_shape(data), "requested_sku": str(product_id),
              "label_field_shapes": {key: {"container": response_shape(data[key]),
                  "first_item": response_shape(data[key][0]) if data[key] else None}
                  if isinstance(data.get(key), list) else response_shape(data[key])
                  for key in ("labelCharacteristics", "mainCharacteristics", "features") if key in data},
              "selected_store": store.model_dump(), "selected_sap_id": sap, "selected_store_verified": True,
              "scope": "selected_store_product_detail" if branch_bound else "general_product_detail",
              "detail_branch_verified": branch_bound, "product_identity_verified": False,
              "variant_verified": False, "nutrition_verified": False, "nutrition_basis": "unknown",
              "note": "Диагностика точной карточки. Подтверждение выбора магазина и привязка самой карточки учитываются отдельно."}
    master = data.get("masterData") if isinstance(data, dict) else None
    plu = product_sku(data) if isinstance(data, dict) else None
    if plu != str(product_id) or data.get("plu") is not None and str(data["plu"]) != str(product_id):
        return result | {"error_code": "product_identity_unverified"}
    result["product_identity_verified"] = True
    title = clean(data.get("title")) if isinstance(data.get("title"), str) else ""
    if title.casefold() != expected_name.casefold() or amount_from_name(title) != expected_amount:
        return result | {"error_code": "product_variant_unverified"}
    label_fields, truncated = public_label_fields(data)
    units = {key: master[key] for key in ("unit", "unitName", "quantum", "quantumStep", "weight", "volume")
             if key in master and (type(master[key]) in (int, float) and math.isfinite(master[key])
                                   or isinstance(master[key], str) and len(master[key]) <= 64)}
    result.update(status="observed", variant_verified=True, sku=plu, title=title, source_units=units,
                  package={"amount": expected_amount[0], "unit": expected_amount[1], "basis": "exact_title"},
                  label_fields=label_fields, label_fields_truncated=truncated,
                  label_state="observed_uninterpreted" if any(label_fields.values()) else
                              "empty" if label_fields else "not_disclosed")
    nutrition = product_nutrition(data)
    if nutrition.basis != 'unknown':
        result.update(nutrition=nutrition.model_dump(exclude_none=True),nutrition_verified=True,nutrition_basis=nutrition.basis,
                      nutrition_observed_at=observed_at,label_state='observed',
                      nutrition_complete=all(getattr(nutrition,key) is not None for key in ('kcal','protein','fat','carbs')))
    return result


async def category_page(reader, store, sap, category_id, page):
    data = await reader.rpc("catalog/product/feed", "POST", {
        "filter": {"category": category_id}, "page": page, "perPage": CATEGORY_PAGE_SIZE,
        "withBestProductReviews": False,
    })
    if not response_binding(data, store, sap):
        raise ValueError("category_feed_sap_unverified")
    if data.get("categoryId") is not None and str(data["categoryId"]) != str(category_id):
        raise ValueError("category_feed_id_changed")
    pager, items = data.get("paginator"), data.get("items")
    if (not isinstance(pager, dict) or type(pager.get("current")) is not int or pager["current"] != page
            or type(pager.get("nextPageExists")) is not bool or not isinstance(items, list)
            or len(items) > CATEGORY_PAGE_SIZE or not all(isinstance(item, dict) for item in items)
            or not items and pager["nextPageExists"]):
        raise ValueError("category_feed_page_unverified")
    return data, pager, items


def saved_category_boundary(previous, store_id, category_id):
    if not isinstance(previous, dict):
        raise ValueError("category_resume_report_unverified")
    pages = previous.get("pages")
    store = previous.get("selected_store")
    if (previous.get("source") != "perekrestok" or previous.get("scope") != "selected_store_category_feed"
            or previous.get("status") not in ("observed","partial") or previous.get("selected_store_verified") is not True
            or not isinstance(store, dict) or store.get("id") != str(store_id)
            or not isinstance(store.get("address"), str) or not store["address"].strip()
            or previous.get("request_filter") != {"category": category_id}
            or not isinstance(pages, list) or not pages or not isinstance(last := pages[-1], dict)):
        raise ValueError("category_resume_report_unverified")
    pager, skus = last.get("paginator"), last.get("sku_rows")
    if (not isinstance(pager, dict) or pager.get("nextPageExists") is not True
            or type(page := last.get("page")) is not int or page < 1 or pager.get("current") != page
            or not isinstance(skus, list)):
        raise ValueError("category_resume_boundary_unverified")
    before_page = previous.get("checked_boundary_page")
    prior = previous.get("prior_sku_ids", [])
    if (not isinstance(prior, list) or len(prior) != len({sku for sku in prior if isinstance(sku,str) and sku})
            or (before_page is not None and (type(before_page) is not int or before_page < 1 or not prior))
            or (before_page is None and prior)):
        raise ValueError("category_resume_boundary_unverified")
    seen = set(prior)
    if page != (before_page or 0) + len(pages):
        raise ValueError("category_resume_boundary_unverified")
    for expected, entry in enumerate(pages,(before_page or 0)+1):
        row_ids = entry.get("sku_rows") if isinstance(entry,dict) else None
        if (not isinstance(row_ids,list) or not 1 <= len(row_ids) <= CATEGORY_PAGE_SIZE
                or not all(isinstance(sku,str) and sku for sku in row_ids)
                or type(entry.get("page")) is not int or entry["page"] != expected
                or entry.get("overlap_with_previous_pages") != 0
                or len(row_ids) != len(set(row_ids)) or seen.intersection(row_ids)):
            raise ValueError("category_resume_boundary_unverified")
        seen.update(row_ids)
    return page, skus, seen


def category_product_evidence(items, sku_rows, store, observed_at, rejections):
    offers = []
    observations = []
    fields = {"catalog_product_id", "name", "url", "price_rub", "price_basis", "regular_price_rub",
              "amount", "amount_unit", "observed_at", "availability", "stock_observed_at", "stock_evidence",
              "quantity_promotion"}
    for item, sku in zip(items, sku_rows, strict=True):
        row_rejections = Counter()
        offer = parse_product(item, store, observed_at, rejections=row_rejections)
        if offer is not None:
            offers.append(offer.model_dump(include=fields, exclude_none=True))
        rejections.update(row_rejections)
        if sku is None:
            continue
        availability = retail_availability(item)
        observation = {"sku": sku, "availability": availability, "price_rejection": next(iter(row_rejections), None)}
        if availability != "unknown":
            observation.update(stock_observed_at=observed_at, stock_evidence="perekrestok_retail_feed_balance_state")
        retail_category = item.get("catalogPrimaryCategory")
        if isinstance(retail_category, dict) and type(retail_category.get("id")) in (str,int):
            observation["catalog_primary_category_id"] = str(retail_category["id"])
        tag = item.get("priceTag")
        has_quantity_terms = (offer is not None and offer.quantity_promotion is not None
                              or "quantity_terms_unconfirmed" in row_rejections)
        if has_quantity_terms and isinstance(tag, dict):
            observation["source_price_fields"] = {
                field: tag[field] for field in sorted(PRICE_TERM_FIELDS & tag.keys())
                if tag[field] is None or type(tag[field]) is int or (type(tag[field]) is float and math.isfinite(tag[field]))
            }
            condition = tag.get("discountCondition")
            observation["discount_condition_shape"] = response_shape(condition)
            if isinstance(condition, dict):
                facts = {field: condition[field] for field in sorted(QUANTITY_CONDITION_FIELDS & condition.keys())
                         if type(condition[field]) is int or (type(condition[field]) is float and math.isfinite(condition[field]))}
                if isinstance(basis := condition.get("basePriceType"), str) and re.fullmatch(r"[A-Za-z_]{1,48}", basis):
                    facts["basePriceType"] = basis
                observation["source_quantity_condition"] = facts
        observations.append(observation)
    return offers, observations


async def read_category_products(reader, store_id, category_id, *, max_pages, previous=None):
    if not source_enabled():
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    if not re.fullmatch(r"[1-9][0-9]{0,11}", str(category_id)):
        raise ValueError("invalid_category_id")
    if not 1 <= max_pages <= 2:
        raise ValueError("invalid_category_window")
    category_id = int(category_id)
    boundary = None if previous is None else saved_category_boundary(previous, store_id, category_id)
    store, sap = await select_catalog_store(reader, store_id)
    page_start = 1
    prior_skus = set()
    if boundary:
        if (previous.get("selected_sap_id") != sap or
                normalized_address(previous["selected_store"].get("address")) != normalized_address(store.address)):
            raise ValueError("category_resume_branch_changed")
        previous_page, expected_skus, prior_skus = boundary
        _, pager, anchor_rows = await category_page(reader, store, sap, category_id, previous_page)
        if [product_sku(item) for item in anchor_rows] != expected_skus or not pager["nextPageExists"]:
            verify_selection(await reader.rpc("user/current"), store, sap)
            return {"source": "perekrestok", "status": "partial", "scope": "selected_store_category_feed",
                    "error_code": "category_page_changed", "checked_boundary_page": previous_page,
                    "full_assortment_verified": False}
        page_start = previous_page + 1
    pages = []
    seen = set()
    rejections = Counter()
    failure = None
    for page in range(page_start, page_start + max_pages):
        try:
            data, pager, items = await category_page(reader, store, sap, category_id, page)
        except (ValueError, NetworkBlocked, asyncio.TimeoutError, BudgetExceeded) as error:
            if not pages or getattr(reader,"access_blocked",False):
                raise
            failure = {"page": page, "error_code": "category_page_context_unverified" if isinstance(error,ValueError)
                       else "category_page_read_failed"}
            if type(status := getattr(reader,"access_http_status",None)) is int:
                failure["http_status"] = status
            break
        observed_at = now()
        sku_rows = [product_sku(item) for item in items]
        skus = {sku for sku in sku_rows if sku is not None}
        offers, observations = category_product_evidence(items, sku_rows, store, observed_at, rejections)
        pages.append({
            "page": page, "observed_at": observed_at, "rows_returned": len(items), "sku_rows": sku_rows,
            "duplicate_sku_rows": len(items) - sku_rows.count(None) - len(skus),
            "overlap_with_previous_pages": len((seen | prior_skus) & skus), "sku_categories": product_categories(items),
            "paginator": {key: pager[key] for key in PAGE_COUNTER_FIELDS & pager.keys()
                          if type(pager[key]) in {int, bool}},
            "paginator_shape": response_shape(pager), "response_shape": response_shape(data),
            "example_product_shape": response_shape(items[0]) if items else None,
            "offers": offers, "product_observations": observations,
        })
        seen.update(skus)
        if pages[-1]["overlap_with_previous_pages"] or pages[-1]["duplicate_sku_rows"]:
            failure = {"page":page,"error_code":"category_page_overlap"}
            break
        if not pager["nextPageExists"]:
            break
    verify_selection(await reader.rpc("user/current"), store, sap)
    result = {"source": "perekrestok", "sales_channel": "direct", "status": "partial" if failure else "observed",
            "read_method": "native_browser", "source_url": API + "catalog/product/feed",
            "selected_store": store.model_dump(), "selected_sap_id": sap, "selected_store_verified": True,
            "request_filter": {"category": category_id}, "scope": "selected_store_category_feed",
            "checked_boundary_page": page_start - 1 if boundary else None, "prior_sku_ids": sorted(prior_skus),
            "pages": pages, "unique_skus_returned": len(seen), "price_rejection_counts": dict(rejections),
            "end_of_feed_reported": not pages[-1]["paginator"]["nextPageExists"],
            "category_product_counts_verified": False, "full_assortment_verified": False}
    if failure:
        result.update(error_code=failure["error_code"],failed_page=failure)
    return result


async def read_category_summary(reader, store_id, category_id):
    """Keep the publisher's group counts separate from the product paginator."""
    if not source_enabled():
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    if not re.fullmatch(r"[1-9][0-9]{0,11}", str(category_id)):
        raise ValueError("invalid_category_id")
    store, sap = await select_catalog_store(reader, store_id)
    route = f"catalog/category/feed/{category_id}"
    data = await reader.rpc(route)
    observed_at = now()
    verify_selection(await reader.rpc("user/current"), store, sap)
    branch_bound = response_binding(data, store, sap)
    parent, items = data.get("category"), data.get("items")
    if not isinstance(parent, dict) or str(parent.get("id")) != str(category_id) or not isinstance(items, list):
        return {"source": "perekrestok", "status": "partial", "scope": "category_widget_response_unverified",
                "error_code": "category_widget_schema_unverified", "response_shape": response_shape(data),
                "full_assortment_verified": False}
    catalogs = parent.get("catalogs")
    groups = []
    for item in items:
        category = item.get("category") if isinstance(item, dict) else None
        if not isinstance(category, dict) or type(category.get("id")) not in (str,int):
            continue
        count, products = item.get("count"), item.get("products")
        skus = [product_sku(product) for product in products if isinstance(product, dict)] if isinstance(products, list) else []
        groups.append({
            "category_id": str(category["id"]), "title": clean(str(category.get("title") or ""))[:200],
            "publisher_count": count if type(count) is int and count >= 0 else None,
            "preview_sku_rows": skus,
        })
    return {"source": "perekrestok", "sales_channel": "direct", "status": "observed",
            "source_url": API + route, "observed_at": observed_at, "request_filter": {"category": int(category_id)},
            "selected_store": store.model_dump(), "selected_sap_id": sap, "selected_store_verified": True,
            "scope": "selected_store_category_widgets" if branch_bound else "general_category_widgets",
            "category_branch_verified": branch_bound, "category_product_counts_verified": False,
            "category_title": clean(str(parent.get("title") or ""))[:200],
            "catalog_ids": [str(value) for value in catalogs if str(value).isdecimal()] if isinstance(catalogs, list) else [],
            "groups": groups, "unknown_groups": len(items) - len(groups), "full_assortment_verified": False}


async def inspect_catalog(transport, store_id, *, budget_seconds=55, max_requests=6, category_id=None, previous=None,
                          category_summary=False, product_id=None, expected_name=None):
    """Reuse the configured source policy, worker lock and normal failure backoff."""
    if not source_enabled():
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    if not 10 <= budget_seconds <= 60 or not 1 <= max_requests <= 6:
        raise ValueError("catalog_inspection_budget_invalid")
    if not re.fullmatch(r"[1-9][0-9]{0,11}", str(store_id)):
        raise ValueError("invalid_store_id")
    if category_id is not None and not re.fullmatch(r"[1-9][0-9]{0,11}", str(category_id)):
        raise ValueError("invalid_category_id")
    if previous is not None and category_id is None:
        raise ValueError("category_resume_requires_category_id")
    if category_summary and (category_id is None or previous is not None):
        raise ValueError("invalid_category_summary_request")
    if product_id is not None:
        if category_id is not None or previous is not None or category_summary:
            raise ValueError("product_detail_requires_separate_request")
        if not re.fullmatch(r"[1-9][0-9]{0,13}", str(product_id)):
            raise ValueError("invalid_product_id")
        if not isinstance(expected_name, str) or not 1 <= len(expected_name) <= 500 or amount_from_name(expected_name)[0] is None:
            raise ValueError("expected_product_package_required")
    elif expected_name is not None:
        raise ValueError("expected_name_requires_product_id")
    category_cost = 4 if previous is None else 5
    if category_id is not None and max_requests <= category_cost:
        return {"source": "perekrestok", "status": "partial", "error_code": "request_budget",
                "request_budget": {"used": 0, "limit": max_requests}}
    if not transport.runtime.is_dir():
        return {"source": "perekrestok", "status": "disabled", "error_code": "worker_unconfigured"}
    budget = Budget(max_requests)
    token = current_budget.set(budget)
    reader = Perekrestok(transport)
    async def read():
        try:
            if product_id is not None:
                return await read_product_detail(reader, store_id, product_id, expected_name)
            if category_id is not None:
                if category_summary:
                    return await read_category_summary(reader, store_id, category_id)
                return await read_category_products(reader, store_id, category_id,
                    max_pages=max_requests - category_cost, previous=previous)
            return await read_catalog_tree(reader, store_id)
        except ValueError as error:
            return {"source": "perekrestok", "status": "partial", "error_code": "context_unverified",
                    "failure_scope": "source" if error.args == ("catalog_directory_unverified",) else "branch"}
    try:
        result = await asyncio.wait_for(reader.with_worker(read,
            ready_timeout=min(45, budget_seconds)), budget_seconds)
        if isinstance(result, SourceResult):
            failure = result.browser_evidence
            result = result.model_dump(include={"source", "status", "error_code", "message", "read_method"})
            if failure.get("failure_scope") in {"source", "branch"}:
                result["failure_scope"] = failure["failure_scope"]
            status = failure.get("http_status")
            if type(status) is int and 100 <= status <= 599:
                result["http_status"] = status
            if product_id is not None:
                result.update(scope="product_detail_read", source_url=API + f"catalog/product/plu{product_id}",
                              requested_sku=str(product_id), nutrition_verified=False)
            if category_summary:
                result.update(scope="category_widget_read", source_url=API + f"catalog/category/feed/{category_id}",
                              request_filter={"category": int(category_id)}, full_assortment_verified=False)
                if status == 404:
                    result.update(status="partial", error_code="category_widget_not_found",
                                  message="Счётчик категории по этому адресу не возвращён.")
    except BudgetExceeded:
        result = {"source": "perekrestok", "status": "partial", "error_code": "request_budget"}
    except asyncio.TimeoutError:
        result = {"source": "perekrestok", "status": "partial", "error_code": "timeout"}
    finally:
        current_budget.reset(token)
        await reader.close()
    return result | {"request_budget": {"used": budget.used, "limit": budget.limit}}
