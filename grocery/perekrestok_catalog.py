"""One native GET /catalog observation, separate from prices and coverage counts.

The saved official client's getCatalog uses this exact read route. A selected
session alone does not establish that the returned navigation belongs to that
branch. Only an explicit matching response SAP binds this observation to it.
"""
from __future__ import annotations

import asyncio
import math
import re

from .budget import Budget, BudgetExceeded, current_budget
from .models import SearchRequest, SourceResult, now
from .normalize import clean
from .perekrestok import API, Perekrestok, selected_store, verify_selection
from .preferences import sales_scope_allowed, source_policy


CONTAINERS = {"items", "catalogs", "sections", "categories", "children", "category"}
PUBLIC_FIELDS = {"id", "name", "title", "parentId", "isAdultContent", "hasAvailableProducts",
                 "productCount", "totalCount"}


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
            from .ranking import normalized_address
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


async def read_catalog_tree(reader, store_id):
    if not re.fullmatch(r"[1-9][0-9]{0,11}", str(store_id)):
        raise ValueError("invalid_store_id")
    if not source_policy("perekrestok")["search_allowed"] or not sales_scope_allowed("perekrestok", "direct"):
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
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


async def inspect_catalog(transport, store_id, *, budget_seconds=55, max_requests=6):
    """Reuse the configured source policy, worker lock and normal failure backoff."""
    if not source_policy("perekrestok")["search_allowed"] or not sales_scope_allowed("perekrestok", "direct"):
        return {"source": "perekrestok", "status": "disabled", "error_code": "excluded_source"}
    if not 10 <= budget_seconds <= 60 or not 1 <= max_requests <= 6:
        raise ValueError("catalog_inspection_budget_invalid")
    if not re.fullmatch(r"[1-9][0-9]{0,11}", str(store_id)):
        raise ValueError("invalid_store_id")
    if not transport.runtime.is_dir():
        return {"source": "perekrestok", "status": "disabled", "error_code": "worker_unconfigured"}
    budget = Budget(max_requests)
    token = current_budget.set(budget)
    reader = Perekrestok(transport)
    async def read():
        try:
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
    except BudgetExceeded:
        result = {"source": "perekrestok", "status": "partial", "error_code": "request_budget"}
    except asyncio.TimeoutError:
        result = {"source": "perekrestok", "status": "partial", "error_code": "timeout"}
    finally:
        current_budget.reset(token)
        await reader.close()
    return result | {"request_budget": {"used": budget.used, "limit": budget.limit}}
