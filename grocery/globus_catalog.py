"""Verify an official Globus category under a selected anonymous store context."""
import asyncio
from collections import Counter
from email.utils import parsedate_to_datetime
from math import isfinite
import re
import time
import uuid

import httpx

from .budget import Budget, BudgetExceeded, current_budget
from .catalog_fields import catalog_field_coverage
from .globus_availability import matching_storefront_status, storefront_availability
from .globus_prices import has_weight_fields, rubles_per_kg, weight_display, weight_price_details
from .models import now
from .normalize import assorted_product, clean, number
from .preferences import sales_scope_allowed, source_policy
from .product_links import globus_product_path
from .product_media import image_url
from .providers import Globus
from .transport import NeedsLogin, NetworkBlocked

CATEGORY_ROUTE = "catalog:product-list"
PAGE_SIZE = 40
MAX_REQUESTS = 8
NAVIGATION_REQUESTS = 6
NAVIGATION_ROUTE = "header"
CATEGORY_PATH = re.compile(r"/catalog(?:/[a-z0-9-]+-[1-9][0-9]{0,11}){1,5}/?")
SKU = re.compile(r"[A-Za-z0-9_]{1,48}")
ACCESS_STOPS = {401: "needs_login", 403: "http_forbidden", 429: "rate_limited"}


def category_arguments(path):
    if not isinstance(path, str) or not CATEGORY_PATH.fullmatch(path):
        raise ValueError("globus_category_path_invalid")
    path = path.rstrip("/") + "/"
    return {"url": path, "category_id": int(path.rstrip("/").rsplit("-", 1)[1]), "sort": "default",
            "include": ["category", "products"], "is_tag": False, "is_edlp": False}


def inspect_product(row, *, store_id=None, observed_at=None):
    raw_sku = row.get("id")
    sku = str(raw_sku) if type(raw_sku) in (str, int) else ""
    if not SKU.fullmatch(sku) or sku == "0":
        raise ValueError("globus_category_sku_unverified")
    observation = {"sku": sku}
    if store_id and observed_at:
        if status := storefront_availability(row, sku=sku, store_id=store_id, stamp=observed_at):
            observation["catalog_availability"] = status
    optional, required = row.get("name_optional"), row.get("name_required")
    if isinstance(optional, str) and clean(optional) and isinstance(required, str):
        observation["name"] = clean(f"{optional} {required}")
        if variant := clean(required):
            observation["seller_variant"] = variant
        if path := globus_product_path(row.get("url")):
            observation["product_path"] = path
        if url := Globus.product_image(row):
            observation["photo_url"] = url
    category = row.get("main_category_id")
    if type(category) is int and category > 0:
        observation["product_main_category_id"] = category
    # One package or piece can be corroborated by the independently labelled display price.
    weight = weight_display(row)
    if weight is None and has_weight_fields(row):
        return observation
    if amount := weight[0] if weight else Globus.package_display_price(row):
        observed_price = rubles_per_kg(amount, weight[1]) if weight else amount / 100
        observation.update(display_price_rub=observed_price, price_basis="kg" if weight else "package")
        if weight:
            observation["weight_price"] = weight_price_details(row, *weight, amount)
        if ordinary := Globus.ordinary_display_price(row, amount):
            observation["ordinary_price_rub"] = rubles_per_kg(ordinary, weight[1]) if weight else ordinary / 100
            if ordinary > amount:
                observation["display_price_requires_loyalty"] = True
        else:
            observation["price_conditions_unverified"] = True
    return observation


def valid_page(page, expected_page):
    if not isinstance(page, dict):
        raise ValueError("globus_category_page_unverified")
    pager, products = page.get("pagination"), page.get("products")
    if (not isinstance(pager, dict) or not isinstance(products, list)
            or any(type(pager.get(key)) is not int for key in ("page", "per_page", "total", "total_page"))
            or pager["page"] != expected_page or pager["per_page"] != PAGE_SIZE):
        raise ValueError("globus_category_page_unverified")
    total = pager["total"]
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    if (total < 0 or pager["total_page"] != pages or not 1 <= expected_page <= max(pages, 1)
            or len(products) != min(PAGE_SIZE, total - PAGE_SIZE * (expected_page - 1))):
        raise ValueError("globus_category_page_unverified")
    skus = [row.get("sku") if isinstance(row, dict) else None for row in products]
    if any(not isinstance(sku, str) or not SKU.fullmatch(sku) or sku == "0" for sku in skus):
        raise ValueError("globus_category_sku_unverified")
    if len(set(skus)) != len(skus):
        raise ValueError("globus_category_overlap")
    return total, pages, skus


def read_saved_pages(previous, store_id, arguments):
    if previous is None:
        return []
    if (not isinstance(previous, dict) or previous.get("source") != "globus"
            or previous.get("scope") != "selected_store_category" or previous.get("store_id") != store_id
            or previous.get("source_url") != Globus.base + CATEGORY_ROUTE or previous.get("request") != arguments
            or previous.get("selected_context_verified") is not True
            or not isinstance(pages := previous.get("pages"), list) or not pages):
        raise ValueError("globus_category_resume_unverified")
    seen = set()
    tallies = set()
    for index, page in enumerate(pages, 1):
        total, max_page, skus = valid_page(page, index)
        if seen.intersection(skus) or not isinstance(page.get("observed_at"), str):
            raise ValueError("globus_category_resume_unverified")
        seen.update(skus)
        tallies.add((total, max_page))
    if len(tallies) != 1:
        raise ValueError("globus_category_resume_unverified")
    return list(pages)


async def category_page(globus, headers, arguments, page, store_id):
    response = await globus.t.json(globus.base + CATEGORY_ROUTE, method="POST", headers=headers,
        json=arguments | {"pagination": {"per_page": PAGE_SIZE, "page": page}}, follow_redirects=False)
    if not isinstance(response, dict) or response.get("errors") or not isinstance(data := response.get("data"), dict):
        raise ValueError("globus_category_response_unverified")
    category, products = data.get("category"), data.get("products")
    if (not isinstance(category, dict) or type(category.get("id")) is not int or category["id"] != arguments["category_id"]
            or not isinstance(category.get("name"), str) or not clean(category["name"])
            or not isinstance(products, dict) or not isinstance(items := products.get("items"), list)
            or not all(isinstance(item, dict) for item in items)):
        raise ValueError("globus_category_response_unverified")
    observed_at = now()
    evidence = {"observed_at": observed_at, "category_name": clean(category["name"]),
                "pagination": products.get("pagination"),
                "products": [inspect_product(item, store_id=store_id, observed_at=observed_at) for item in items]}
    total, _, _ = valid_page(evidence, page)
    returned_path = data.get("url")
    # The source omits the URL for an empty category while still returning its exact ID and count.
    if (not isinstance(returned_path, str) or (returned_path.rstrip("/") != arguments["url"].rstrip("/")
            and not (returned_path == "" and total == 0))):
        raise ValueError("globus_category_response_unverified")
    return evidence


def category_statuses(pages, store_id):
    for page in pages:
        for item in page["products"]:
            value = item.get("catalog_availability")
            state = matching_storefront_status(value, sku=item["sku"], store_id=store_id)
            if state and value["observed_at"] == page["observed_at"]:
                yield item["sku"], state


def report(store_id, arguments, pages, budget, directory, error=None):
    products = [item for page in pages for item in page["products"]]
    unresolved = {item["sku"] for item in products if assorted_product(item.get("name"))}
    exact_names = {item["sku"] for item in products if item.get("name") and item["sku"] not in unresolved}
    availability = dict(category_statuses(pages, store_id))
    total = pages[0]["pagination"]["total"] if pages else None
    reached_end = bool(pages) and len(pages) == max(pages[0]["pagination"]["total_page"], 1)
    result = {
        "source": "globus", "store_id": store_id, "scope": "selected_store_category", "source_url": Globus.base + CATEGORY_ROUTE,
        "request": arguments, "selected_context_verified": bool(pages), "store_format": directory.get("store_format"),
        "store_name": directory.get("store_name"), "store_address": directory.get("store_address"),
        "pages": pages, "request_budget": {"used": budget.used, "limit": budget.limit},
        "status": "observed" if pages and error is None else "partial",
        "published_category_read_complete": reached_end and len(products) == total,
        "physical_shelf_verified": False,
        "catalog_field_coverage": catalog_field_coverage((item["sku"] for item in products), reported_total=total,
            price=(item["sku"] for item in products if item.get("ordinary_price_rub") is not None),
            availability=availability.keys() & exact_names, exact_name=exact_names),
        "catalog_availability_counts": dict(Counter(availability.values())) | {"unknown": len(products) - len(availability)},
        "unresolved_variant_skus": sorted(unresolved),
        "display_prices_observed": sum("display_price_rub" in item for item in products),
        "price_conditions_unverified": sum(item.get("price_conditions_unverified") is True for item in products),
        "photo_url_candidates": sum(item["sku"] not in unresolved and bool(image_url("globus", item.get("photo_url")))
                                    for item in products),
    }
    return result | (error or {})


async def directory_store(transport, headers, store_id):
    location = await transport.json(Globus.base + "directories/stores", headers=headers, follow_redirects=False)
    return directory_store_from_response(location, store_id)


def directory_store_from_response(location, store_id):
    """Use one current official directory response for a selected-store read."""
    if not isinstance(location, dict) or location.get("errors") or not isinstance(location.get("data"), dict):
        raise ValueError("globus_store_not_verified")
    stores = (location.get("data") or {}).get("stores", [])
    if not isinstance(stores, list):
        raise ValueError("globus_store_not_verified")
    matches = [row for row in stores if isinstance(row, dict) and str(row.get("id")) == store_id]
    if len(matches) != 1 or not isinstance(matches[0].get("name"), str) or not clean(matches[0]["name"]):
        raise ValueError("globus_store_not_verified")
    store = matches[0]
    address = clean(store["full_addr"]) if isinstance(store.get("full_addr"), str) else None
    position = store.get("location")
    latitude = number(position.get("latitude")) if isinstance(position, dict) else None
    longitude = number(position.get("longitude")) if isinstance(position, dict) else None
    coordinates = ({"store_latitude": latitude, "store_longitude": longitude}
                   if latitude is not None and longitude is not None and -90 <= latitude <= 90 and -180 <= longitude <= 180
                   else {})
    return {"store_name": clean(store["name"]), "store_address": address, "store_format":
            "globus_lavka" if "лавка" in store["name"].casefold() else "hypermarket", **coordinates}


def same_directory_store(selected, previous):
    return (selected["store_name"] == previous.get("store_name")
            and (not previous.get("store_address") or selected["store_address"] == previous["store_address"]))


def navigation_nodes(response):
    data = response.get("data") if isinstance(response, dict) and not response.get("errors") else None
    menu = data.get("menu") if isinstance(data, dict) else None
    roots = menu.get("catalog") if isinstance(menu, dict) else None
    if not isinstance(roots, list) or not roots:
        raise ValueError("globus_navigation_unverified")
    pending = [(node, ()) for node in reversed(roots)]
    nodes = []
    seen = set()
    while pending:
        node, parents = pending.pop()
        if not isinstance(node, dict):
            raise ValueError("globus_navigation_unverified")
        node_id = node.get("id")
        name = node.get("name")
        children = node.get("categories")
        if (type(node_id) is not int or node_id in seen or not isinstance(name, str) or not clean(name)
                or (children is not None and not isinstance(children, list)) or len(parents) >= 5):
            raise ValueError("globus_navigation_unverified")
        args = category_arguments(node.get("url"))
        if args["category_id"] != node_id:
            raise ValueError("globus_navigation_unverified")
        nodes.append({"id": node_id, "name": clean(name), "url": args["url"],
                      "parent_ids": list(parents), "child_rows": len(children or ())})
        seen.add(node_id)
        pending.extend((child, (*parents, node_id)) for child in reversed(children or ()))
    return nodes, len(roots)


def category_http_error(error):
    status = error.response.status_code
    retry = error.response.headers.get("Retry-After")
    code = ACCESS_STOPS.get(status, "rate_limited" if retry else "globus_source_unavailable")
    details = {"error_code": code, "http_status": status}
    if retry:
        try:
            clock = time.time()
            stamp = clock + int(retry) if retry.isascii() and retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
            if isfinite(stamp) and stamp > clock:
                details["retry_after"] = stamp
        except (OverflowError, OSError, TypeError, ValueError):
            pass
    return details


async def inspect_navigation(transport, store_id, *, charge_parent=False, directory_response=None):
    if not isinstance(store_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", store_id):
        raise ValueError("globus_store_id_invalid")
    if not source_policy("globus")["search_allowed"] or not sales_scope_allowed("globus", "direct"):
        return {"source": "globus", "status": "disabled", "error_code": "excluded_source"}
    globus = Globus(transport)
    budget = Budget(NAVIGATION_REQUESTS, parent=current_budget.get() if charge_parent else None)
    headers = {"X-App-Id": str(uuid.uuid4())}
    report = {"source": "globus", "scope": "selected_store_navigation", "store_id": store_id,
              "source_url": Globus.base + NAVIGATION_ROUTE, "selected_context_verified": False,
              "category_exhaustiveness_verified": False, "category_revision_verified": False,
              "navigation_rows": 0, "nodes": [], "status": "partial"}
    token = current_budget.set(budget)
    try:
        async with asyncio.timeout(30):
            directory = (directory_store_from_response(directory_response, store_id)
                         if directory_response is not None else await directory_store(transport, headers, store_id))
            await globus.guest_context(headers, allow_new=True)
            await globus.select_store_context(headers, store_id)
            response = await transport.json(Globus.base + NAVIGATION_ROUTE, method="POST", headers=headers,
                                            json={"include": ["dropdown", "menu"]}, follow_redirects=False)
            nodes, roots = navigation_nodes(response)
            await globus.confirm_store_context(headers, store_id)
            report.update(directory, status="observed", selected_context_verified=True, observed_at=now(),
                          navigation_roots=roots, navigation_rows=len(nodes), nodes=nodes)
    except ValueError as exc:
        reason = str(exc)
        report["error_code"] = reason if re.fullmatch(r"globus_[a-z_]+", reason) else "globus_context_unverified"
    except PermissionError:
        report["error_code"] = "globus_guest_context_unverified"
    except httpx.HTTPStatusError as exc:
        report.update(category_http_error(exc))
    except NetworkBlocked:
        report["error_code"] = "network_blocked"
    except NeedsLogin:
        report["error_code"] = "needs_login"
    except BudgetExceeded:
        report["error_code"] = "request_budget"
    except (TimeoutError, httpx.RequestError):
        report["error_code"] = "globus_source_unavailable"
    finally:
        current_budget.reset(token)
    return report | {"request_budget": {"used": budget.used, "limit": budget.limit}}


async def inspect_category(transport, store_id, category_path, *, max_requests=8, previous=None):
    if not isinstance(store_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", store_id):
        raise ValueError("globus_store_id_invalid")
    if not 6 <= max_requests <= MAX_REQUESTS:
        raise ValueError("globus_category_budget_invalid")
    arguments = category_arguments(category_path)
    if not source_policy("globus")["search_allowed"] or not sales_scope_allowed("globus", "direct"):
        return {"source": "globus", "status": "disabled", "error_code": "excluded_source"}
    pages = read_saved_pages(previous, store_id, arguments)
    budget = Budget(max_requests)
    directory = {key: previous.get(key) for key in ("store_format", "store_name", "store_address")} if previous else {}
    if pages and len(pages) == max(pages[-1]["pagination"]["total_page"], 1):
        return report(store_id, arguments, pages, budget, directory)
    if pages and max_requests < 7:
        return report(store_id, arguments, pages, budget, directory, {"error_code": "request_budget"})
    globus = Globus(transport)
    headers = {"X-App-Id": str(uuid.uuid4())}
    token = current_budget.set(budget)
    staged = []
    error = None
    try:
        async with asyncio.timeout(45):
            selected = await directory_store(transport, headers, store_id)
            if pages and not same_directory_store(selected, directory):
                raise ValueError("globus_category_branch_changed")
            await globus.guest_context(headers, allow_new=True)
            await globus.select_store_context(headers, store_id)
            seen = set()
            if pages:
                # Product ordering and the retailer's counter must survive reopening the saved boundary.
                prior = pages[-1]
                anchor = await category_page(globus, headers, arguments, len(pages), store_id)
                if valid_page(anchor, len(pages)) != valid_page(prior, len(pages)):
                    raise ValueError("globus_category_boundary_changed")
                seen.update(item["sku"] for page in pages for item in page["products"])
            while budget.remaining() > 1:
                number = len(pages) + len(staged) + 1
                page = await category_page(globus, headers, arguments, number, store_id)
                total, max_page, skus = valid_page(page, number)
                first = pages[0] if pages else staged[0] if staged else page
                if first["pagination"]["total"] != total or first["category_name"] != page["category_name"]:
                    raise ValueError("globus_category_boundary_changed")
                if seen.intersection(skus):
                    raise ValueError("globus_category_overlap")
                seen.update(skus)
                staged.append(page)
                if number == max(max_page, 1):
                    break
            await globus.confirm_store_context(headers, store_id)
            pages.extend(staged)
            directory = selected
    except ValueError as exc:
        reason = str(exc)
        error = {"error_code": reason if re.fullmatch(r"globus_[a-z_]+", reason) else "globus_context_unverified"}
    except PermissionError:
        error = {"error_code": "globus_guest_context_unverified"}
    except httpx.HTTPStatusError as exc:
        error = {"error_code": "globus_source_unavailable", "http_status": exc.response.status_code}
    except (TimeoutError, httpx.RequestError, BudgetExceeded):
        error = {"error_code": "globus_source_unavailable"}
    finally:
        current_budget.reset(token)
    return report(store_id, arguments, pages, budget, directory, error)
