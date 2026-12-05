"""Read a bounded Globus category packet under one verified guest selection."""

import asyncio
from datetime import datetime
from math import isfinite
import re
from uuid import uuid4

import httpx

from .budget import Budget, BudgetExceeded, current_budget
from .globus_availability import matching_storefront_status
from .globus_catalog import (CATEGORY_ROUTE, MAX_REQUESTS, PAGE_SIZE, SKU, category_arguments,
                             category_http_error, category_page, valid_page)
from .globus_promotions import (PROMOTION_SCOPE, promotion_group_identity, read_promotion_filters,
                                read_promotion_page)
from .models import Offer, SearchRequest, SourceResult, Store, now
from .normalize import assorted_product, clean, finalize_offer
from .preferences import sales_scope_allowed, source_policy
from .product_links import globus_product_path
from .product_media import image_url
from .providers import Globus
from .ranking import normalized_address
from .transport import NeedsLogin, NetworkBlocked


GLOBUS_CATEGORY_SCOPE = "published_product_category"


def _sku_list(value, size):
    return (isinstance(value, list) and len(value) == size
            and all(isinstance(sku, str) and sku != "0" and SKU.fullmatch(sku) for sku in value)
            and len(set(value)) == size)


def _cursor_inputs(state):
    category = state.get("globus_category")
    if (state.get("source") != "globus" or state.get("sales_channel") != "direct"
            or state.get("scope") != GLOBUS_CATEGORY_SCOPE or state.get("globus_generation") is None
            or not isinstance(category, dict)):
        raise ValueError("globus_category_resume_unverified")
    arguments = category_arguments(category.get("path"))
    title = category.get("title")
    if (type(category.get("id")) is not int or category["id"] != arguments["category_id"]
            or category["path"] != arguments["url"] or not isinstance(title, str) or not clean(title)):
        raise ValueError("globus_category_resume_unverified")
    if category.get("scope") == PROMOTION_SCOPE:
        promotion_group_identity(category)
    elif 20 in [category["id"], *category.get("parent_ids", ())]:
        raise ValueError("globus_category_resume_unverified")
    store = Store.model_validate(state.get("store"))
    if (not re.fullmatch(r"[1-9][0-9]{0,9}", store.id) or not normalized_address(store.address)
            or store.latitude is None or store.longitude is None):
        raise ValueError("globus_category_resume_unverified")
    offset, total = state.get("next_offset"), state.get("total_index_hits")
    seen = state.get("seen_ids", [])
    head, boundary = state.get("globus_head", []), state.get("globus_boundary", [])
    if type(offset) is not int or offset < 0 or offset % PAGE_SIZE or not _sku_list(seen, offset):
        raise ValueError("globus_category_resume_unverified")
    if offset == 0:
        if head or boundary or total is not None:
            raise ValueError("globus_category_resume_unverified")
    elif (type(total) is not int or total <= offset or not _sku_list(head, PAGE_SIZE)
          or not _sku_list(boundary, PAGE_SIZE) or not set(head + boundary) <= set(seen)
          or (head != boundary if offset == PAGE_SIZE else bool(set(head) & set(boundary)))):
        raise ValueError("globus_category_resume_unverified")
    return store, arguments, offset, total, set(seen), head, boundary


def _failure(code, stage, *, http_status=None, retry_after=None):
    details = {"stage": stage, "code": code}
    if http_status is not None:
        details["http_status"] = http_status
    evidence = {"read_failure": details}
    if retry_after is not None:
        details["retry_after"] = retry_after
        evidence["retry_after"] = retry_after
    if code in {"needs_login", "http_forbidden", "rate_limited", "network_blocked"}:
        evidence["failure_scope"] = "source"
    return SourceResult(source="globus", status="partial", error_code=code, truncated=True,
                        read_method="access_check", browser_evidence=evidence)


def _ordinary_offer(row, store, category, query, observed, availability):
    price, basis = row.get("ordinary_price_rub"), row.get("price_basis")
    name = row.get("name")
    if (type(price) not in (int, float) or not isfinite(price) or price <= 0
            or basis not in {"kg", "package"} or not name):
        return None
    sku = row["sku"]
    path = globus_product_path(row.get("product_path"))
    metrics = {"catalog_read": {"scope": "published_category", "category_id": category["id"],
                                "category_path": category["path"],
                                "match_query": clean(query).casefold().replace("ё", "е")}}
    if category.get("scope") == PROMOTION_SCOPE:
        metrics["catalog_read"].update(selection_scope=PROMOTION_SCOPE, category_ids=list(category["category_ids"]))
    if availability:
        metrics["catalog_availability"] = availability
    if basis == "kg" and row.get("weight_price") and not row.get("display_price_requires_loyalty"):
        metrics["weight_price"] = row["weight_price"]
    return finalize_offer(Offer(
        id=sku, catalog_product_id=sku, source="globus", name=name, price_rub=price, price_basis=basis,
        store=store, fulfillment="pickup", store_context_verified=True,
        price_context_method="globus_guest_store_readback", observed_at=observed, metrics=metrics,
        price_condition="Без карты" if row.get("display_price_requires_loyalty") else None,
        url="https://www.globus.ru" + path if path else None,
        evidence_urls=[Globus.base + route for route in ("directories/stores", "context", CATEGORY_ROUTE)],
    ))


def _result(state, store, pages, total, offset, seen, head, boundary, filter_observed_at=None):
    category = state["globus_category"]
    ids, prices, availability, variants = [], [], {}, {}
    for page in pages:
        observed = page["observed_at"]
        for row in page["products"]:
            sku = row["sku"]
            ids.append(sku)
            proof = row.get("catalog_availability")
            if (matching_storefront_status(proof, sku=sku, store_id=store.id)
                    and proof["observed_at"] == observed):
                availability[sku] = proof
            name = row.get("name")
            variants[sku] = {"name": name, "product_path": globus_product_path(row.get("product_path")),
                             "photo_url": image_url("globus", row.get("photo_url")),
                             "exact_variant": bool(name and not assorted_product(name))}
            offer = _ordinary_offer(row, store, category, state["query"], observed, availability.get(sku))
            if offer is not None:
                prices.append(offer)
    position = offset + len(ids)
    following = position if position < total else None
    observed = pages[-1]["observed_at"]
    cursor = {**state, "store": store.model_dump(), "offset": offset, "next_offset": following,
              "total_index_hits": total, "product_ids": ids, "seen_ids": sorted(seen),
              "pages_read": len(pages), "globus_head": head, "globus_boundary": boundary,
              "unresolved_product_ids": sorted(set(ids) - {offer.id for offer in prices}),
              "read_at": datetime.fromisoformat(observed).timestamp(), "stop_reason": None}
    if category.get("scope") == PROMOTION_SCOPE:
        cursor.update(globus_filter_total=total, globus_filter_observed_at=filter_observed_at)
    for key in ("read_failure", "retry_after"):
        cursor.pop(key, None)
    branch = {"store_id": store.id, "address": store.address, "distance_m": store.distance_m,
              "state": "offers" if prices else "no_matches" if not ids else "prices_unverified",
              "verified_store_id": store.id, "observed_at": observed}
    return SourceResult(source="globus", status="partial", stores=[store], truncated=following is not None,
                        observed_at=observed, catalog_price_evidence=prices,
                        browser_evidence={"pagination": [cursor], "branches": [branch],
                                          "globus_availability": availability, "globus_variants": variants})


async def read_category_cursor(transport, request: SearchRequest, state: dict, *, max_pages: int) -> SourceResult:
    """Return only newly read rows after both selected-store checks complete."""
    from .continuation import same_branch

    if not source_policy("globus")["search_allowed"] or not sales_scope_allowed("globus", "direct"):
        return _failure("excluded_source", "checkpoint")
    try:
        store, arguments, offset, total, seen, head, boundary = _cursor_inputs(state)
        if type(max_pages) is not int or not 1 <= max_pages <= 3:
            raise ValueError("globus_category_budget_invalid")
    except ValueError:
        return _failure("globus_category_resume_unverified", "checkpoint")

    first_page = offset // PAGE_SIZE + 1
    category = state["globus_category"]
    grouped = category.get("scope") == PROMOTION_SCOPE
    anchors = []
    if offset:
        anchors.append((1, head))
    if offset >= 2 * PAGE_SIZE:
        anchors.append((first_page - 1, boundary))
    budget = Budget(MAX_REQUESTS + int(grouped), parent=current_budget.get())
    if budget.remaining() < 6 + len(anchors) + int(grouped):
        return _failure("request_budget", "checkpoint")

    reader = Globus(transport)
    headers = {"X-App-Id": str(uuid4())}
    token = current_budget.set(budget)
    stage = "directory"
    pages = []
    title = "Акции" if grouped else clean(category["title"])
    filter_observed_at = None
    async def read_page(number):
        if grouped:
            return await read_promotion_page(reader, headers, category, number, store.id)
        return await category_page(reader, headers, arguments, number, store.id)
    try:
        async with asyncio.timeout(45):
            stores = await reader.read_directory(request, headers)
            matches = [selected for selected in stores if selected.id == store.id]
            if len(matches) != 1 or not same_branch(matches[0], store):
                return _failure("context_changed", stage)
            selected, = matches
            stage = "context_before"
            await reader.guest_context(headers, allow_new=True)
            await reader.select_store_context(headers, store.id)

            if grouped:
                stage = "filters"
                filtered_total = await read_promotion_filters(reader, headers, category)
                filter_observed_at = now()
                if total is not None and filtered_total != total:
                    # A new consistent revision may restart; a conflicting
                    # filter/listing response must leave the accepted prefix intact.
                    stage = "revision_page"
                    candidate = await read_page(1)
                    candidate_total, _, _ = valid_page(candidate, 1)
                    if candidate_total != filtered_total or candidate["category_name"] != title:
                        return _failure("globus_promotion_total_changed", stage)
                    stage = "context_after"
                    await reader.confirm_store_context(headers, store.id)
                    return _failure("globus_category_boundary_changed", "revision")
                total = filtered_total

            stage = "boundary"
            for number, expected in anchors:
                page = await read_page(number)
                observed_total, _, ordered = valid_page(page, number)
                if observed_total != total:
                    return _failure("globus_promotion_total_changed" if grouped else "globus_category_boundary_changed", stage)
                if ordered != expected or page["category_name"] != title:
                    return _failure("globus_category_boundary_changed", stage)

            stage = "page"
            for number in range(first_page, first_page + max_pages):
                if budget.remaining() <= 1:
                    break
                page = await read_page(number)
                observed_total, last_page, ordered = valid_page(page, number)
                if page["category_name"] != title or total is not None and observed_total != total:
                    return _failure("globus_promotion_total_changed" if grouped else "globus_category_boundary_changed", stage)
                if seen.intersection(ordered):
                    return _failure("globus_category_overlap", stage)
                total = observed_total
                if number == 1:
                    head = ordered
                boundary = ordered
                seen.update(ordered)
                pages.append(page)
                if number == max(last_page, 1):
                    break

            stage = "context_after"
            if not pages:
                return _failure("request_budget", "page")
            await reader.confirm_store_context(headers, store.id)
            return _result(state, selected, pages, total, offset, seen, head, boundary, filter_observed_at)
    except httpx.HTTPStatusError as error:
        details = category_http_error(error)
        return _failure(details["error_code"], stage, http_status=details["http_status"],
                        retry_after=details.get("retry_after"))
    except NetworkBlocked:
        return _failure("network_blocked", stage)
    except NeedsLogin:
        return _failure("needs_login", stage)
    except BudgetExceeded:
        return _failure("request_budget", stage)
    except TimeoutError:
        return _failure("time_limit", stage)
    except PermissionError:
        return _failure("context_changed", stage)
    except ValueError as error:
        code = str(error)
        if not re.fullmatch(r"globus_[a-z_]+", code):
            code = "context_changed" if stage in {"directory", "context_before", "context_after"} else "globus_category_response_unverified"
        return _failure(code, stage)
    except httpx.RequestError:
        return _failure("globus_source_unavailable", stage)
    finally:
        current_budget.reset(token)
