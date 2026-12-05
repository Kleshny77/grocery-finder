"""Read exact nutrition labels in bounded, restartable groups."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import uuid

import httpx

from .budget import Budget, BudgetExceeded, current_budget
from .catalog_fields import catalog_field_coverage
from .globus_catalog import category_arguments, category_statuses, directory_store, read_saved_pages, same_directory_store
from .models import Nutrition, now
from .normalize import assorted_product, clean, number
from .perekrestok_labels import timestamp
from .preferences import sales_scope_allowed, source_policy
from .product_links import globus_product_path
from .providers import Globus

DETAIL_ROUTE = "catalog/pdp"
DETAIL_SCOPE = "globus_product_label"
LABEL_REQUEST_LIMIT = 16
CHECKPOINT_SIZE = 4
ENERGY_FIELDS = {"energy": "kcal", "protein": "protein", "fat": "fat", "carbohydrate": "carbs"}
DECIMAL = r"[0-9]{1,6}(?:[.,][0-9]{1,6})?"
AMOUNT = re.compile(rf"({DECIMAL})(?:\s*[-–—]\s*({DECIMAL}))?")
LABEL_FIELDS = (*ENERGY_FIELDS.values(), "fiber")
PACKAGE_SEPARATOR = re.compile(r" ?, (?=[0-9][0-9.,-]*\s*(?:кг|г|мл|л|шт)\b)")
PACKAGE_SEPARATOR_IDENTITY_CHECK = "package_separator_v2"


def parse_nutrition(product):
    food_energy = product.get("food_energy")
    if not isinstance(food_energy, dict):
        return None
    nutrients, ranges = {}, {}
    for key, name in ENERGY_FIELDS.items():
        value = food_energy.get(key)
        if isinstance(value, str) and (match := AMOUNT.fullmatch(value.strip())):
            low, high = map(number, match.groups())
            if high is not None and low > high:
                continue
            if high is not None and low < high:
                ranges[name] = [low, high]
            else:
                nutrients[name] = low
        elif type(value) in (int, float):
            try:
                amount = number(value)
            except OverflowError:
                continue
            if amount is not None and amount >= 0:
                nutrients[name] = amount
    # The current product renderer labels the full food_energy block as per 100 g.
    return Nutrition(basis="100g", ranges=ranges, **nutrients) if nutrients or ranges else None


def validated_nutrition(value):
    label = Nutrition.model_validate(value, strict=True)
    scalars = {field: getattr(label, field) for field in LABEL_FIELDS if getattr(label, field) is not None}
    if (label.basis != "100g" or not (scalars or label.ranges)
            or any(not math.isfinite(number) or number < 0 for number in scalars.values())):
        raise ValueError("globus_label_nutrition_unverified")
    for field, bounds in label.ranges.items():
        if (field not in LABEL_FIELDS or field in scalars or len(bounds) != 2
                or not all(math.isfinite(number) for number in bounds) or not 0 <= bounds[0] < bounds[1]):
            raise ValueError("globus_label_nutrition_unverified")
    return label


def complete_nutrition(label):
    return all(label.get(field) is not None or field in label.get("ranges", {}) for field in ENERGY_FIELDS.values())


def label_title(value):
    # Listing and detail titles can space the separator before the package size differently.
    # Decimal commas and the actual quantity or range are part of the variant.
    return PACKAGE_SEPARATOR.sub(" ", clean(value).casefold())


def has_spaced_package_separator(value):
    return any(match[0].startswith(" ") for match in PACKAGE_SEPARATOR.finditer(clean(value).casefold()))


def source_candidates(seed, store_id, arguments):
    pages = read_saved_pages(seed, store_id, arguments)
    if not pages:
        raise ValueError("globus_label_category_required")
    positions = {}
    observed = {}
    for page in pages:
        for row in page["products"]:
            sku = row["sku"]
            observed[sku] = row
            name, path = row.get("name"), row.get("product_path")
            if isinstance(name, str) and 1 <= len(name) <= 500 and clean(name) and path and globus_product_path(path) == path:
                positions[sku] = (name, path, page["observed_at"])
    inputs = [store_id, seed.get("store_name"), seed.get("store_address"), arguments,
              [[page["observed_at"], page["pagination"], [row["sku"] for row in page["products"]]] for page in pages],
              list(positions.items())]
    fingerprint = hashlib.sha256(json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return positions, observed, fingerprint


def restore_labels(previous, store_id, fingerprint, positions):
    if previous is None:
        return []
    if (not isinstance(previous, dict) or previous.get("source") != "globus"
            or previous.get("scope") != "globus_category_labels" or previous.get("store_id") != store_id
            or previous.get("seed_fingerprint") != fingerprint
            or not isinstance(attempts := previous.get("attempts"), list) or len(attempts) > len(positions)):
        raise ValueError("globus_label_resume_unverified")
    for (sku, (name, path, catalogue_stamp)), attempt in zip(positions.items(), attempts):
        if (not isinstance(attempt, dict)
                or attempt.get("source") != "globus" or attempt.get("sales_channel") != "direct"
                or attempt.get("scope") != DETAIL_SCOPE or attempt.get("source_url") != Globus.base + DETAIL_ROUTE
                or attempt.get("selected_store_id") != store_id or attempt.get("selected_store_verified") is not True
                or attempt.get("sku") != sku or attempt.get("name") != name or attempt.get("product_path") != path
                or attempt.get("category_observed_at") != catalogue_stamp
                or not isinstance(observed := attempt.get("observed_at"), str)
                or not isinstance(checked := attempt.get("context_checked_at"), str)
                or not timestamp(catalogue_stamp) <= timestamp(observed) <= timestamp(checked) <= datetime.now(timezone.utc)):
            raise ValueError("globus_label_resume_unverified")
        status = attempt.get("status")
        if status in ("observed", "label_missing", "variant_unresolved"):
            if attempt.get("returned_sku") != sku or attempt.get("returned_product_path") != path:
                raise ValueError("globus_label_resume_unverified")
            if "returned_name" in attempt and (not isinstance(attempt["returned_name"], str)
                    or label_title(attempt["returned_name"]) != label_title(name)):
                raise ValueError("globus_label_resume_unverified")
            if status == "observed":
                validated_nutrition(attempt.get("nutrition"))
            if status == "variant_unresolved" and not assorted_product(name):
                raise ValueError("globus_label_resume_unverified")
        elif status not in ("product_missing", "identity_unverified"):
            raise ValueError("globus_label_resume_unverified")
        if status != "observed" and "nutrition" in attempt:
            raise ValueError("globus_label_resume_unverified")
    return list(attempts)


async def read_product_label(globus, headers, store_id, sku, expected):
    name, path, category_stamp = expected
    url = Globus.base + DETAIL_ROUTE
    common = {"source": "globus", "sales_channel": "direct", "scope": DETAIL_SCOPE, "source_url": url,
              "selected_store_id": store_id, "sku": sku, "name": name, "product_path": path,
              "category_observed_at": category_stamp}
    try:
        body = await globus.t.json(url, method="POST", headers=headers, json={"id": sku, "url": path},
                                 follow_redirects=False)
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 404 or "retry-after" in error.response.headers:
            raise
        return common | {"status": "product_missing", "observed_at": now()}
    data = body.get("data") if isinstance(body, dict) and not body.get("errors") else None
    product = data.get("product") if isinstance(data, dict) else None
    stamp = now()
    if not isinstance(product, dict):
        raise ValueError("globus_label_response_unverified")
    return common | product_label_evidence(product, sku, name, path, stamp)


def product_label_evidence(product, sku, name, path, stamp):
    returned_path = globus_product_path(product.get("url"))
    returned_sku = product.get("id")
    if (not (type(returned_sku) in (str, int) and str(returned_sku) == sku) or returned_path != path
            or not isinstance(product.get("name"), str) or label_title(product["name"]) != label_title(name)):
        return {"status": "identity_unverified", "observed_at": stamp,
                "identity_check": PACKAGE_SEPARATOR_IDENTITY_CHECK}
    common = {"returned_sku": str(returned_sku), "returned_product_path": returned_path,
              "observed_at": stamp, "returned_name": clean(product["name"])}
    if assorted_product(name):
        return common | {"status": "variant_unresolved"}
    if nutrition := parse_nutrition(product):
        return common | {"status": "observed", "nutrition": nutrition.model_dump(exclude_none=True)}
    return common | {"status": "label_missing"}


def nutrition_report(seed, store_id, positions, observed, fingerprint, attempts, budget, error=None):
    unresolved = {sku for sku, row in observed.items() if assorted_product(row.get("name"))}
    exact_names = {sku for sku, row in observed.items() if row.get("name") and sku not in unresolved}
    measured = [row for row in attempts if row["status"] == "observed" and row["sku"] not in unresolved]
    nutrition = {row["sku"]: "100g" for row in measured if complete_nutrition(row["nutrition"])}
    complete_ranges = sum(row["sku"] in nutrition and bool(row["nutrition"].get("ranges")) for row in attempts)
    total = seed["pages"][0]["pagination"]["total"]
    return {"source": "globus", "scope": "globus_category_labels", "store_id": store_id,
            "category_id": seed["request"]["category_id"], "seed_fingerprint": fingerprint,
            "status": "partial" if error or len(attempts) != len(observed) else "observed",
            "attempts": attempts, "label_candidates": len(positions), "pending_skus": len(positions) - len(attempts),
            "missing_product_paths": len(observed) - len(positions),
            "label_results_without_values": len(attempts) - len(measured),
            "label_values_observed": len(measured),
            "unresolved_variant_skus": sorted(unresolved),
            "complete_labels_with_ranges": complete_ranges,
            "catalog_field_coverage": catalog_field_coverage(observed, reported_total=total,
                price=(sku for sku, row in observed.items() if row.get("ordinary_price_rub") is not None),
                exact_name=exact_names, nutrition=nutrition,
                availability=(sku for sku, _ in category_statuses(seed["pages"], store_id) if sku in exact_names)),
            "published_category_read_complete": len(observed) == total,
            "physical_shelf_verified": False, "request_budget": {"used": budget.used, "limit": budget.limit}} | (error or {})


async def inspect_labels(transport, store_id, category_path, *, seed, previous=None, max_requests=8, budget_seconds=45):
    if not isinstance(store_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", store_id):
        raise ValueError("globus_store_id_invalid")
    if not 6 <= max_requests <= LABEL_REQUEST_LIMIT or not 10 <= budget_seconds <= 60:
        raise ValueError("globus_label_budget_invalid")
    if not source_policy("globus")["search_allowed"] or not sales_scope_allowed("globus", "direct"):
        return {"source": "globus", "status": "disabled", "error_code": "excluded_source"}
    positions, observed, fingerprint = source_candidates(seed, store_id, category_arguments(category_path))
    attempts = restore_labels(previous, store_id, fingerprint, positions)
    pending = list(positions.items())[len(attempts):]
    budget = Budget(max_requests)
    if not pending:
        return nutrition_report(seed, store_id, positions, observed, fingerprint, attempts, budget)
    globus = Globus(transport)
    headers = {"X-App-Id": str(uuid.uuid4())}
    token = current_budget.set(budget)
    error = None
    try:
        async with asyncio.timeout(budget_seconds):
            selected = await directory_store(transport, headers, store_id)
            if not same_directory_store(selected, seed):
                raise ValueError("globus_label_branch_changed")
            await globus.guest_context(headers, allow_new=True)
            await globus.select_store_context(headers, store_id)
            offset = 0
            while offset < len(pending) and budget.remaining() >= 2:
                group = pending[offset:offset + min(CHECKPOINT_SIZE, budget.remaining() - 1)]
                staged = [await read_product_label(globus, headers, store_id, sku, expected) for sku, expected in group]
                await globus.confirm_store_context(headers, store_id)
                confirmed_at = now()
                attempts.extend(row | {"selected_store_verified": True, "context_checked_at": confirmed_at} for row in staged)
                offset += len(group)
    except ValueError as exc:
        reason = str(exc)
        error = {"error_code": reason if re.fullmatch(r"globus_[a-z_]+", reason) else "globus_context_unverified"}
    except PermissionError:
        error = {"error_code": "globus_guest_context_unverified"}
    except httpx.HTTPStatusError as exc:
        error = {"error_code": "globus_label_source_unavailable", "http_status": exc.response.status_code}
        if (retry := exc.response.headers.get("Retry-After")) and len(retry) <= 64:
            error["retry_after"] = retry
    except (TimeoutError, httpx.RequestError, BudgetExceeded):
        error = {"error_code": "globus_label_source_unavailable"}
    finally:
        current_budget.reset(token)
    return nutrition_report(seed, store_id, positions, observed, fingerprint, attempts, budget, error)
