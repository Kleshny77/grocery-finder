"""Bounded native taxonomy and product observations for one selected branch.

The saved official client's getCatalog uses this exact read route. A selected
session alone does not establish that the returned navigation belongs to that
branch. Only an explicit matching response SAP binds this observation to it.
"""
from __future__ import annotations

import asyncio
from collections import Counter
import hashlib
import json
import math
import re
import time

import httpx

from .budget import Budget, BudgetExceeded, current_budget
from .catalog_fields import catalog_field_coverage
from .models import SearchRequest, SourceResult, now
from .normalize import amount_from_name, clean
from .perekrestok import (API, Perekrestok, parse_product, price_label_texts, product_categories, product_nutrition, product_photo_urls,
                          product_sku, retail_availability, retail_basis, retail_weight_unit, selected_store,
                          startup_evidence, verify_selection)
from .perekrestok_labels import detail_sale_basis_verified, exact_identity, observed_nutrition, timestamp
from .preferences import sales_scope_allowed, source_policy
from .product_media import PHOTO_FORMATS, image_url, verify_photo
from .ranking import normalized_address
from .transport import NetworkBlocked


CONTAINERS = {"items", "catalogs", "sections", "categories", "children", "category"}
PUBLIC_FIELDS = {"id", "name", "title", "parentId", "isAdultContent", "hasAvailableProducts",
                 "productCount", "totalCount"}
CATEGORY_PAGE_SIZE = 48
CATALOG_INSPECTION_MAX_REQUESTS = 7
LABEL_INSPECTION_MAX_REQUESTS = 16
LABEL_CHECKPOINT_SIZE = 4
LABEL_SELECTION_REQUESTS = 3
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


async def read_product_detail(reader, store_id, product_id, expected_name, *, expected_weighted=False):
    """Read one official PLU detail; session context and response binding are separate."""
    if not source_enabled():
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    if not re.fullmatch(r"[1-9][0-9]{0,13}", str(product_id)):
        raise ValueError("invalid_product_id")
    if not isinstance(expected_name, str) or not 1 <= len(expected_name) <= 500:
        raise ValueError("invalid_expected_product_name")
    expected_name = clean(expected_name)
    if not expected_name or (not expected_weighted and amount_from_name(expected_name)[0] is None):
        raise ValueError("expected_product_package_required")
    store, sap = await select_catalog_store(reader, store_id)
    # The official product-page consumer passes productId="plu" + the PLU,
    # distinct from the response's internal numeric product id.
    route = "catalog/product/plu" + str(product_id)
    data = await reader.rpc(route)
    observed_at = now()
    verify_selection(await reader.rpc("user/current"), store, sap)
    return product_detail_evidence(data, store, sap, str(product_id), expected_name, observed_at, now(),
                                   expected_weighted=expected_weighted)


def source_sale_units(master):
    if not isinstance(master,dict):
        return {}
    return {key:master[key] for key in ("unit","unitName","quantum","quantumStep","weight","volume")
            if key in master and (type(master[key]) in (int,float) and math.isfinite(master[key])
                                  or isinstance(master[key],str) and len(master[key]) <= 64)}


def product_detail_evidence(data, store, sap, product_id, expected_name, observed_at, context_checked_at,
                            *, expected_weighted=False):
    route = "catalog/product/plu" + product_id
    expected_amount = amount_from_name(expected_name)
    branch_bound = response_binding(data, store, sap)
    result = {"source": "perekrestok", "sales_channel": "direct", "status": "partial",
              "read_method": "native_browser", "transport": "headless_camoufox_api",
              "source_url": API + route, "observed_at": observed_at, "context_checked_at": context_checked_at,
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
    if expected_weighted:
        result["expected_weighted"] = True
    master = data.get("masterData") if isinstance(data, dict) else None
    plu = product_sku(data) if isinstance(data, dict) else None
    if plu != str(product_id) or data.get("plu") is not None and str(data["plu"]) != str(product_id):
        return result | {"error_code": "product_identity_unverified"}
    result["product_identity_verified"] = True
    title = clean(data.get("title")) if isinstance(data.get("title"), str) else ""
    if (not title or title.casefold() != expected_name.casefold()
            or (expected_weighted and not retail_weight_unit(master))
            or (not expected_weighted and (master.get("unitName") == "кг"
                                           or expected_amount[0] is None or amount_from_name(title) != expected_amount))):
        return result | {"error_code": "product_variant_unverified"}
    label_fields, truncated = public_label_fields(data)
    result.update(status="observed", variant_verified=True, sku=plu, title=title, source_units=source_sale_units(master),
                  label_fields=label_fields, label_fields_truncated=truncated,
                  label_state="observed_uninterpreted" if any(label_fields.values()) else
                              "empty" if label_fields else "not_disclosed")
    if expected_weighted:
        result["sale_basis"] = "kg"
    else:
        result["package"] = {"amount":expected_amount[0],"unit":expected_amount[1],"basis":"exact_title"}
    nutrition = product_nutrition(data)
    if nutrition.basis != 'unknown':
        result.update(nutrition=nutrition.model_dump(exclude_none=True),nutrition_verified=True,nutrition_basis=nutrition.basis,
                      nutrition_observed_at=observed_at,label_state='observed',
                      nutrition_complete=all(getattr(nutrition,key) is not None for key in ('kcal','protein','fat','carbs')))
    return result


def category_label_queue(report, store_id):
    store = report.get("selected_store") if isinstance(report, dict) else None
    if (not isinstance(store, dict) or store.get("id") != str(store_id)
            or not isinstance(store.get("address"), str) or not normalized_address(store["address"])
            or report.get("source") != "perekrestok" or report.get("sales_channel") != "direct"
            or report.get("source_url") != API + "catalog/product/feed"
            or report.get("scope") != "selected_store_category_feed" or report.get("status") != "observed"
            or report.get("selected_store_verified") is not True
            or not isinstance(sap := report.get("selected_sap_id"), str) or not sap
            or not isinstance(filters := report.get("request_filter"), dict)
            or type(category := filters.get("category")) is not int or category < 1
            or not isinstance(pages := report.get("pages"), list) or not 1 <= len(pages) <= 2):
        raise ValueError("label_category_report_unverified")
    candidates = {}
    weighted_skus = set()
    seen = set()
    priced = set()
    availability = set()
    excluded = set()
    windows = []
    photos = {}
    for page in pages:
        if (not isinstance(page, dict) or not isinstance(rows := page.get("sku_rows"), list)
                or len(rows) > CATEGORY_PAGE_SIZE or not isinstance(page.get("observed_at"), str)
                or any(sku is not None and (not isinstance(sku, str) or not re.fullmatch(r"[1-9][0-9]{0,13}", sku))
                       for sku in rows)):
            raise ValueError("label_category_page_unverified")
        page_skus = {sku for sku in rows if sku is not None}
        if len(page_skus) != len(rows) - rows.count(None) or seen & page_skus:
            raise ValueError("label_category_page_overlap")
        seen.update(page_skus)
        titles = {}
        sale_bases = {}
        unverified_weight = set()
        # Older verified reports only carried titles for offers with a numeric price.
        for field, key in (("product_observations", "sku"), ("offers", "catalog_product_id")):
            entries = page.get(field, [])
            if not isinstance(entries, list):
                raise ValueError("label_category_row_unverified")
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(sku := entry.get(key), str) or sku not in page_skus:
                    raise ValueError("label_category_row_unverified")
                if entry.get("price_rejection") == "adult_excluded":
                    excluded.add(sku)
                    continue
                if field == "product_observations" and "source_units" in entry:
                    units = entry["source_units"]
                    if not isinstance(units,dict):
                        raise ValueError("label_category_variant_unverified")
                    basis = "kg" if retail_weight_unit(units) else retail_basis(units)
                    if basis:
                        sale_bases.setdefault(sku,set()).add(basis)
                    elif units.get("unitName") == "кг":
                        unverified_weight.add(sku)
                if (field == "offers" and type(price := entry.get("price_rub")) in (int,float)
                        and math.isfinite(price) and price > 0
                        and entry.get("price_basis") in ("package","kg")):
                    priced.add(sku)
                    if entry["price_basis"] == "kg" and (entry.get("amount") is not None
                            or entry.get("amount_unit","unknown") != "unknown"):
                        unverified_weight.add(sku)
                    else:
                        sale_bases.setdefault(sku,set()).add(entry["price_basis"])
                if (entry.get("availability") in ("confirmed", "unavailable")
                        and entry.get("stock_evidence") == "perekrestok_retail_feed_balance_state"
                        and entry.get("stock_observed_at")
                        and entry.get("stock_observed_at") == page["observed_at"]):
                    availability.add(sku)
                name = entry.get("name")
                if isinstance(name, str) and 1 <= len(name) <= 500:
                    title = clean(name)
                    if sku in titles and titles[sku].casefold() != title.casefold():
                        raise ValueError("label_category_variant_ambiguous")
                    titles[sku] = title
                    if field == "product_observations" and "photo_urls" in entry:
                        urls = entry["photo_urls"]
                        if (not isinstance(urls, list) or not 1 <= len(urls) <= 2
                                or not all(image_url("perekrestok", url) for url in urls) or sku in photos):
                            raise ValueError("category_photo_seed_unverified")
                        photos[sku] = (urls[0], page["observed_at"])
        if any(len(values)>1 for values in sale_bases.values()):
            raise ValueError("label_category_variant_ambiguous")
        for sku in rows:
            title = titles.get(sku)
            if not title or sku in excluded or sku in unverified_weight:
                continue
            if sale_bases.get(sku) == {"kg"}:
                weighted_skus.add(sku)
            elif amount_from_name(title)[0] is None:
                continue
            candidates[sku] = title
        windows.append((page["observed_at"], rows))
    identity = [str(store_id), normalized_address(store["address"]), sap, category, windows, list(candidates.items())]
    candidate_photos = {sku:image for sku,image in photos.items() if sku in candidates}
    if candidate_photos:
        identity.append(sorted(candidate_photos.items()))
    if weighted_skus:
        identity.append(["kg",sorted(weighted_skus)])
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    photo_url_counts = Counter(url for url, _ in candidate_photos.values())
    return {"store_id": str(store_id), "store_address": store["address"], "sap_id": sap, "category_id": category,
            "seed_fingerprint": fingerprint, "seed_observed_skus": len(seen), "excluded_skus": len(excluded),
            "candidates": candidates, "weighted_skus": weighted_skus, "observed_skus": seen, "price_skus": priced - excluded,
            "availability_skus": availability - excluded,
            "photo_candidates": {sku: candidate_photos[sku] for sku in candidates
                                 if sku in candidate_photos and photo_url_counts[candidate_photos[sku][0]] == 1}}


def label_checkpoint(attempt, queue, sku, name):
    weighted = sku in queue["weighted_skus"]
    if (not isinstance(attempt, dict) or attempt.get("status") not in ("observed", "partial")
            or attempt.get("requested_sku") != sku or attempt.get("expected_name") != name
            or (attempt.get("expected_weighted") is True) != weighted
            or attempt.get("source_url") != API + "catalog/product/plu" + sku
            or not isinstance(attempt.get("observed_at"), str) or not isinstance(attempt.get("context_checked_at"), str)):
        raise ValueError("label_resume_unverified")
    fields = ("requested_sku", "expected_name", "source_url", "observed_at", "context_checked_at", "status")
    result = {key: attempt[key] for key in fields}
    if weighted:
        result["expected_weighted"] = True
    if attempt.get("status") == "partial" and attempt.get("error_code") == "label_detail_not_found":
        if attempt.get("http_status") != 404:
            raise ValueError("label_resume_unverified")
        return result | {"error_code": "label_detail_not_found", "http_status": 404}
    branch = attempt.get("selected_store")
    if (attempt.get("source") != "perekrestok" or attempt.get("sales_channel") != "direct"
            or attempt.get("selected_store_verified") is not True or attempt.get("selected_sap_id") != queue["sap_id"]
            or not isinstance(branch, dict) or branch.get("id") != queue["store_id"]
            or not isinstance(branch.get("address"), str)
            or normalized_address(branch["address"]) != normalized_address(queue["store_address"])
            or type(branch_bound := attempt.get("detail_branch_verified")) is not bool
            or attempt.get("scope") != ("selected_store_product_detail" if branch_bound else "general_product_detail")):
        raise ValueError("label_resume_unverified")
    result.update(source="perekrestok", sales_channel="direct", selected_store_verified=True,
                  selected_sap_id=queue["sap_id"], selected_store={"id": queue["store_id"], "address": queue["store_address"]},
                  detail_branch_verified=branch_bound, scope=attempt["scope"], nutrition_verified=False,
                  product_identity_verified=attempt.get("product_identity_verified") is True,
                  variant_verified=attempt.get("variant_verified") is True)
    if result["status"] == "partial" and attempt.get("error_code") in (
            "product_identity_unverified", "product_variant_unverified"):
        return result | {"error_code": attempt["error_code"]}
    if (result["status"] != "observed" or not result["product_identity_verified"] or not result["variant_verified"]
            or attempt.get("sku") != sku or not isinstance(title := attempt.get("title"), str)
            or title.casefold() != name.casefold()):
        raise ValueError("label_resume_unverified")
    result.update(sku=sku, title=title)
    if not detail_sale_basis_verified(attempt,weighted):
        raise ValueError("label_resume_unverified")
    if weighted:
        result.update(sale_basis="kg",source_units=source_sale_units(attempt["source_units"]))
    if attempt.get("nutrition_verified") is True:
        nutrition = observed_nutrition(attempt.get("nutrition"))
        if (nutrition.basis != attempt.get("nutrition_basis")
                or attempt.get("nutrition_observed_at") != attempt["observed_at"]):
            raise ValueError("label_resume_unverified")
        result.update(nutrition=nutrition.model_dump(exclude_none=True), nutrition_verified=True,
                      nutrition_basis=nutrition.basis, nutrition_observed_at=attempt["observed_at"],
                      nutrition_complete=all(getattr(nutrition, name) is not None
                                             for name in ("kcal", "protein", "fat", "carbs")))
    return result


def category_label_resume(previous, queue):
    if previous is None:
        return []
    if (not isinstance(previous, dict) or previous.get("source") != "perekrestok"
            or previous.get("scope") != "category_product_labels"
            or previous.get("seed_fingerprint") != queue["seed_fingerprint"]
            or not isinstance(attempts := previous.get("attempts"), list)
            or len(attempts) > len(queue["candidates"])):
        raise ValueError("label_resume_unverified")
    return [label_checkpoint(attempt, queue, sku, name)
            for (sku, name), attempt in zip(queue["candidates"].items(), attempts)]


def category_photo_resume(previous, queue):
    checks = previous.get("photo_checks", {}) if previous else {}
    if not isinstance(checks, dict) or not checks.keys() <= queue["photo_candidates"].keys():
        raise ValueError("category_photo_resume_unverified")
    for sku, check in checks.items():
        url, observed_at = queue["photo_candidates"][sku]
        if (not isinstance(check, dict) or check.get("url") != url or check.get("observed_at") != observed_at
                or not isinstance(check.get("checked_at"), str)):
            raise ValueError("category_photo_resume_unverified")
        listed_at = check.get("evidence_listed_at", observed_at)
        if (not isinstance(listed_at, str) or timestamp(check["checked_at"]) < timestamp(listed_at)
                or "evidence_listed_at" in check and check.get("state") != "working"):
            raise ValueError("category_photo_resume_unverified")
        if check.get("state") == "working":
            if (not isinstance(check.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", check["sha256"])
                    or not isinstance(check.get("mime"), str) or check["mime"] not in PHOTO_FORMATS):
                raise ValueError("category_photo_resume_unverified")
        elif check.get("state") not in ("not_found", "invalid_image"):
            raise ValueError("category_photo_resume_unverified")
    return dict(checks)


def label_queue_result(queue, attempts, new_requests=0):
    exact_names = set()
    nutrition = {}
    for row in attempts:
        if (row.get("status") != "observed" or row.get("product_identity_verified") is not True
                or row.get("variant_verified") is not True):
            continue
        sku = row.get("sku")
        exact_names.add(sku)
        if row.get("nutrition_verified") is True and row.get("nutrition_complete") is True:
            try:
                label = observed_nutrition(row.get("nutrition"))
            except (TypeError, ValueError):
                continue
            if (label.basis == row.get("nutrition_basis") and label.basis in ("100g", "100ml")
                    and all(getattr(label, name) is not None for name in ("kcal", "protein", "fat", "carbs"))):
                nutrition[sku] = label.basis
    photos = queue.get("photo_checks", {})
    hashes = Counter(photo["sha256"] for photo in photos.values() if photo["state"] == "working")
    working_photos = {sku for sku, photo in photos.items()
                      if photo["state"] == "working" and hashes[photo["sha256"]] == 1}
    result = {
        "source": "perekrestok", "sales_channel": "direct", "scope": "category_product_labels",
        "store_id": queue["store_id"], "category_id": queue["category_id"], "seed_fingerprint": queue["seed_fingerprint"],
        "status": "observed" if new_requests or attempts or photos else "partial",
        "seed_observed_skus": queue["seed_observed_skus"], "eligible_skus": len(queue["candidates"]),
        "excluded_skus": queue["excluded_skus"],
        "missing_exact_variant": queue["seed_observed_skus"] - queue["excluded_skus"] - len(queue["candidates"]),
        "pending_skus": len(queue["candidates"]) - len(attempts), "new_detail_requests": new_requests,
        "nutrition_verified_skus": sum(row.get("nutrition_verified") is True for row in attempts),
        "complete_kbju_skus": sum(row.get("nutrition_complete") is True for row in attempts),
        "field_coverage": catalog_field_coverage(queue["observed_skus"], reported_total=None,
            price=queue["price_skus"], availability=queue["availability_skus"], nutrition=nutrition,
            exact_name=exact_names, working_photo=working_photos),
        "attempts": attempts, "full_assortment_verified": False,
    }
    if queue["photo_candidates"] or photos:
        result.update(photo_checks=photos, photo_candidate_skus=len(queue["photo_candidates"]),
                      reused_photo_skus=sum("evidence_listed_at" in photo for photo in photos.values()),
                      pending_photo_skus=len(queue["photo_candidates"]) - len(photos))
    return result


async def read_category_photos(transport, queue, attempts, request_limit, seconds):
    """Check only the CDN, keeping each confirmed label and each original feed timestamp."""
    from .perekrestok_photos import PerekrestokPhotos

    checks = queue["photo_checks"]
    if runtime := getattr(transport, "runtime", None):
        PerekrestokPhotos(runtime).reuse_category_checks(queue, time.time())
    budget = Budget(request_limit)
    token = current_budget.set(budget)
    pending = [sku for sku in queue["photo_candidates"] if sku not in checks]
    stop = {}
    try:
        async with asyncio.timeout(seconds):
            for sku in pending[:request_limit]:
                url, observed_at = queue["photo_candidates"][sku]
                photo = await verify_photo(transport.http, "perekrestok", url)
                if photo["state"] == "unverified":
                    stop = {"error_code": "photo_read_unverified"}
                    break
                checks[sku] = photo | {"url": url, "observed_at": observed_at}
    except httpx.HTTPStatusError as error:
        stop = {"error_code": "photo_access_restricted", "http_status": error.response.status_code}
        if retry := error.response.headers.get("Retry-After"):
            stop["retry_after"] = retry
    except (TimeoutError, httpx.TimeoutException):
        stop = {"error_code": "photo_timeout"}
    finally:
        current_budget.reset(token)
    return label_queue_result(queue, attempts) | {"request_budget": {"used": budget.used, "limit": request_limit}} | (
        {"status": "partial"} | stop if stop else {})


async def read_label_checkpoint(reader, queue, store, sap, candidates):
    details = []
    for sku, name in candidates:
        try:
            data = await reader.rpc("catalog/product/plu" + sku)
        except NetworkBlocked:
            if getattr(reader, "access_http_status", None) != 404:
                raise
            data = None
        details.append((sku, name, data, now()))
    verify_selection(await reader.rpc("user/current"), store, sap)
    context_checked_at = now()
    accepted = []
    for sku, name, data, observed_at in details:
        weighted = sku in queue["weighted_skus"]
        if data is None:
            attempt = {"requested_sku": sku, "status": "partial", "error_code": "label_detail_not_found",
                       "http_status": 404, "observed_at": observed_at, "context_checked_at": context_checked_at,
                       "source_url": API + "catalog/product/plu" + sku}
            if weighted:
                attempt["expected_weighted"] = True
        else:
            attempt = product_detail_evidence(data, store, sap, sku, name, observed_at, context_checked_at,
                                              expected_weighted=weighted)
        accepted.append(label_checkpoint(attempt | {"expected_name": name}, queue, sku, name))
    return accepted


async def read_category_labels(reader, queue, attempts, limit):
    store, sap = await select_catalog_store(reader, queue["store_id"])
    if sap != queue["sap_id"] or normalized_address(store.address) != normalized_address(queue["store_address"]):
        raise ValueError("label_category_branch_changed")
    first_pending = len(attempts)
    pending = list(queue["candidates"].items())[first_pending:first_pending + limit]
    for offset in range(0, len(pending), LABEL_CHECKPOINT_SIZE):
        candidates = pending[offset:offset + LABEL_CHECKPOINT_SIZE]
        # A failed read or context check leaves the previous verified prefix available.
        attempts.extend(await read_label_checkpoint(reader, queue, store, sap, candidates))
    return label_queue_result(queue, attempts, len(attempts) - first_pending)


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


def category_variant_rows(items):
    """Ordered product identities and native units, independent of price or balance."""
    result = []
    for item in items:
        units = source_sale_units(item.get("masterData"))
        weighted = retail_weight_unit(units)
        identity = exact_identity(product_sku(item),item.get("title"),weighted=weighted)
        result.append({"identity":list(identity),"source_units":units}
                      if identity and (weighted or units.get("unitName")=="шт") else None)
    return result


def saved_variant_rows(skus, variants):
    if not isinstance(variants,list) or len(variants)!=len(skus):
        raise ValueError("category_variant_rows_unverified")
    result = []
    for sku,variant in zip(skus,variants,strict=True):
        if variant is None:
            result.append(None)
            continue
        if (not isinstance(variant,dict) or variant.keys()!={"identity","source_units"}
                or not isinstance(identity:=variant["identity"],list) or len(identity)!=4 or identity[0]!=sku
                or not isinstance(units:=variant["source_units"],dict) or source_sale_units(units)!=units):
            raise ValueError("category_variant_rows_unverified")
        weighted = retail_weight_unit(units)
        exact = exact_identity(sku,identity[1],weighted=weighted)
        if (not exact or tuple(identity)!=exact or not (weighted or units.get("unitName")=="шт")):
            raise ValueError("category_variant_rows_unverified")
        result.append({"identity":list(exact),"source_units":source_sale_units(units)})
    return result


def same_category_variants(expected, actual):
    # Missing legacy metadata remains SKU-only; a later replay cannot upgrade it.
    if expected is None:
        return True
    return len(expected)==len(actual) and all(old is None or new is not None
        and old["identity"]==new["identity"]
        and all(new["source_units"].get(key)==value for key,value in old["source_units"].items())
        for old,new in zip(expected,actual,strict=True))


def category_head(store_id, sap, category_id, rows, observed_at, *, variants=None):
    if (not isinstance(rows, list) or len(rows) > CATEGORY_PAGE_SIZE
            or any(sku is not None and (not isinstance(sku, str) or not re.fullmatch(r"[1-9][0-9]{0,13}", sku)) for sku in rows)
            or len({sku for sku in rows if sku is not None}) != len(rows) - rows.count(None)
            or not isinstance(observed_at, str)):
        raise ValueError("category_head_unverified")
    timestamp(observed_at)
    if None in rows:
        return None
    identity = [str(store_id), sap, int(category_id), observed_at, rows]
    if variants is not None:
        variants = saved_variant_rows(rows,variants)
        identity.append(variants)
    generation = hashlib.sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()
    return {"generation": generation, "sku_rows": list(rows), "observed_at": observed_at,
            **({"variant_rows":variants} if variants is not None else {})}


def saved_category_head(report, store_id, category_id):
    """Retain the original ordered head; legacy reports may carry the actual page one."""
    pages = report.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ValueError("category_head_unverified")
    head = report.get("category_head")
    if head is None:
        first = pages[0]
        if not isinstance(first, dict) or first.get("page") != 1 or "observed_at" not in first:
            return None
        return category_head(store_id, report.get("selected_sap_id"), category_id,
                             first.get("sku_rows"), first["observed_at"],variants=first.get("variant_rows"))
    if not isinstance(head, dict):
        raise ValueError("category_head_unverified")
    expected = category_head(store_id, report.get("selected_sap_id"), category_id,
                             head.get("sku_rows"), head.get("observed_at"),variants=head.get("variant_rows"))
    if expected is None or head.get("generation") != expected["generation"]:
        raise ValueError("category_head_unverified")
    first = pages[0]
    if (isinstance(first, dict) and first.get("page") == 1 and "observed_at" in first
            and (first.get("sku_rows") != expected["sku_rows"] or first["observed_at"] != expected["observed_at"])):
        raise ValueError("category_head_unverified")
    if (isinstance(first,dict) and first.get("page")==1 and "variant_rows" in first
            and expected.get("variant_rows") is not None
            and saved_variant_rows(first["sku_rows"],first["variant_rows"])!=expected["variant_rows"]):
        raise ValueError("category_head_unverified")
    if checked := head.get("rechecked_at"):
        if not isinstance(checked, str) or timestamp(checked) < timestamp(expected["observed_at"]):
            raise ValueError("category_head_unverified")
        expected["rechecked_at"] = checked
    return expected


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
        if "variant_rows" in entry:
            saved_variant_rows(row_ids,entry["variant_rows"])
    return page, skus, seen


def category_product_evidence(items, sku_rows, store, observed_at, rejections):
    offers = []
    observations = []
    fields = {"catalog_product_id", "name", "url", "price_rub", "price_basis", "regular_price_rub",
              "amount", "amount_unit", "observed_at", "availability", "stock_observed_at", "stock_evidence",
              "quantity_promotion","weight_promotion"}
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
        if isinstance(title := item.get("title"), str) and 1 <= len(title) <= 500:
            observation["name"] = clean(title)
            units = source_sale_units(item.get("masterData"))
            if units.get("unitName") == "кг":
                observation["source_units"] = units
                photo_anchor = retail_weight_unit(units)
            else:
                photo_anchor = amount_from_name(observation["name"])[0] is not None
            if photo_anchor and "adult_excluded" not in row_rejections:
                if urls := product_photo_urls(item.get("image")):
                    observation["photo_urls"] = urls
        if availability != "unknown":
            observation.update(stock_observed_at=observed_at, stock_evidence="perekrestok_retail_feed_balance_state")
        retail_category = item.get("catalogPrimaryCategory")
        if isinstance(retail_category, dict) and type(retail_category.get("id")) in (str,int):
            observation["catalog_primary_category_id"] = str(retail_category["id"])
        tag = item.get("priceTag")
        has_quantity_terms = (offer is not None and (offer.quantity_promotion is not None or offer.weight_promotion is not None)
                              or "quantity_terms_unconfirmed" in row_rejections)
        if has_quantity_terms and isinstance(tag, dict):
            observation["source_price_fields"] = {
                field: tag[field] for field in sorted(PRICE_TERM_FIELDS & tag.keys())
                if tag[field] is None or type(tag[field]) is int or (type(tag[field]) is float and math.isfinite(tag[field]))
            }
            if isinstance(tag.get("labels"),list):
                observation["source_price_label_texts"] = price_label_texts(tag)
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
    head = None if previous is None else saved_category_head(previous, store_id, category_id)
    if boundary and head is None:
        return {"source": "perekrestok", "status": "partial", "scope": "selected_store_category_feed",
                "error_code": "category_head_unverified", "full_assortment_verified": False}
    store, sap = await select_catalog_store(reader, store_id)
    page_start = 1
    prior_skus = set()
    if boundary:
        if (previous.get("selected_sap_id") != sap or
                normalized_address(previous["selected_store"].get("address")) != normalized_address(store.address)):
            raise ValueError("category_resume_branch_changed")
        previous_page, expected_skus, prior_skus = boundary
        _, pager, anchor_rows = await category_page(reader, store, sap, category_id, previous_page)
        previous_variants = previous["pages"][-1].get("variant_rows")
        if ([product_sku(item) for item in anchor_rows] != expected_skus or not pager["nextPageExists"]
                or not same_category_variants(previous_variants,category_variant_rows(anchor_rows))):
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
        variants = category_variant_rows(items)
        if page == 1:
            head = category_head(store_id, sap, category_id, sku_rows, observed_at,variants=variants)
        skus = {sku for sku in sku_rows if sku is not None}
        offers, observations = category_product_evidence(items, sku_rows, store, observed_at, rejections)
        pages.append({
            "page": page, "observed_at": observed_at, "rows_returned": len(items), "sku_rows": sku_rows,
            "variant_rows":variants,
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
    if head is not None and not failure and not pages[-1]["paginator"]["nextPageExists"]:
        _, head_pager, head_rows = await category_page(reader, store, sap, category_id, 1)
        if ([product_sku(item) for item in head_rows] != head["sku_rows"]
                or not same_category_variants(head.get("variant_rows"),category_variant_rows(head_rows))
                or head_pager["nextPageExists"] is not (pages[-1]["page"] > 1)):
            verify_selection(await reader.rpc("user/current"), store, sap)
            return {"source": "perekrestok", "status": "partial", "scope": "selected_store_category_feed",
                    "error_code": "category_page_changed", "checked_boundary_page": page_start - 1 if boundary else None,
                    "full_assortment_verified": False}
        head = {**head, "rechecked_at": now()}
    verify_selection(await reader.rpc("user/current"), store, sap)
    result = {"source": "perekrestok", "sales_channel": "direct", "status": "partial" if failure else "observed",
            "read_method": "native_browser", "source_url": API + "catalog/product/feed",
            "selected_store": store.model_dump(), "selected_sap_id": sap, "selected_store_verified": True,
            "request_filter": {"category": category_id}, "scope": "selected_store_category_feed",
            "checked_boundary_page": page_start - 1 if boundary else None, "prior_sku_ids": sorted(prior_skus),
            "category_head": head,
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
                          category_summary=False, product_id=None, expected_name=None, labels_from=None, labels_previous=None,
                          verify_photos=False, expected_weighted=False):
    """Reuse the configured source policy, worker lock and normal failure backoff."""
    if not source_enabled():
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    request_limit = LABEL_INSPECTION_MAX_REQUESTS if labels_from is not None else CATALOG_INSPECTION_MAX_REQUESTS
    if not 10 <= budget_seconds <= 60 or not 1 <= max_requests <= request_limit:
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
        if (not isinstance(expected_name,str) or not 1 <= len(expected_name) <= 500 or not clean(expected_name)
                or (not expected_weighted and amount_from_name(expected_name)[0] is None)):
            raise ValueError("expected_product_package_required")
    elif expected_name is not None or expected_weighted:
        raise ValueError("expected_name_requires_product_id")
    if labels_previous is not None and labels_from is None:
        raise ValueError("label_resume_requires_category_report")
    if verify_photos and labels_from is None:
        raise ValueError("photos_require_category_report")
    queue = None
    if labels_from is not None:
        if category_id is not None or product_id is not None:
            raise ValueError("category_labels_require_separate_request")
        queue = category_label_queue(labels_from, store_id)
        attempts = category_label_resume(labels_previous, queue)
        queue["photo_checks"] = category_photo_resume(labels_previous, queue)
        if verify_photos:
            return await read_category_photos(transport, queue, attempts, max_requests, budget_seconds)
        initial_attempts = len(attempts)
        # Reserve one confirmation request per group in addition to selecting the branch once.
        groups, remainder = divmod(max(0, max_requests - LABEL_SELECTION_REQUESTS), LABEL_CHECKPOINT_SIZE + 1)
        detail_limit = groups * LABEL_CHECKPOINT_SIZE + max(0, remainder - 1)
        if initial_attempts == len(queue["candidates"]) or not detail_limit:
            result = label_queue_result(queue, attempts)
            if result["pending_skus"]:
                result.update(status="partial", error_code="request_budget")
            return result | {"request_budget": {"used": 0, "limit": max_requests}}
    category_cost = 4 if previous is None else 5
    if category_id is not None and max_requests <= category_cost:
        return {"source": "perekrestok", "status": "partial", "error_code": "request_budget",
                "request_budget": {"used": 0, "limit": max_requests}}
    if not transport.runtime.is_dir():
        return {"source": "perekrestok", "status": "disabled", "error_code": "worker_unconfigured"}
    budget = Budget(max_requests, parent=current_budget.get())
    token = current_budget.set(budget)
    reader = Perekrestok(transport)
    async def read():
        try:
            if queue is not None:
                return await read_category_labels(reader, queue, attempts, detail_limit)
            if product_id is not None:
                return await read_product_detail(reader,store_id,product_id,expected_name,
                                                 expected_weighted=expected_weighted)
            if category_id is not None:
                if category_summary:
                    return await read_category_summary(reader, store_id, category_id)
                # Reserve a terminal head replay whenever the requested budget permits it.
                pages = max(1, min(2, max_requests - category_cost - 1))
                return await read_category_products(reader, store_id, category_id,
                                                    max_pages=pages, previous=previous)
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
            startup = failure.get("startup")
            if isinstance(startup, dict) and (checked := startup_evidence(startup)):
                result["startup"] = checked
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
    if queue is not None and result.get("scope") != "category_product_labels":
        result = label_queue_result(queue, attempts, len(attempts) - initial_attempts) | result
    return result | {"request_budget": {"used": budget.used, "limit": budget.limit}}
