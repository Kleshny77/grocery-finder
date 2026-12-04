"""Verify exact X5 fields from a saved address cursor without updating prices."""
import asyncio
import time

import httpx

from .background_x5 import BackgroundX5
from .budget import BudgetExceeded, current_budget
from .catalog_queue import CURSOR_FAILURE_COOLDOWN, cursor_channel
from .continuation import same_branch
from .market import variant_name_tokens
from .models import SearchRequest, SourceResult, Store, now
from .normalize import amount_from_name, clean
from .preferences import sales_scope_allowed, source_policy
from .product_media import image_url, verify_photo, x5_image_urls
from .transport import NeedsLogin, NetworkBlocked
from .x5 import conflicting_store, native_nutrition, package_title, x5_access_failure, x5_detail_identity


SOURCE = "pyaterochka"
ACCESS_STOPS = {"access_check", "captcha", "catalog_layout_unverified", "http_forbidden",
                "rate_limited", "network_blocked", "needs_login"}


def exact_detail(anchor, envelope):
    """The enclosing operation has already confirmed the selected store."""
    sku = anchor["sku"]
    store_id = anchor["store_id"]
    data = envelope.get("data", envelope) if isinstance(envelope, dict) else None
    if not isinstance(data, dict):
        return "read_failed", None, None
    article = data.get("plu") or data.get("id")
    if (conflicting_store(envelope, store_id) or conflicting_store(data, store_id)
            or article and str(article) != sku):
        return "context_unverified", None, None
    title = clean(data.get("name") or data.get("title"))
    if not article or not title or not data.get("uom"):
        return "read_failed", None, None
    parsed_title = package_title(title, data)
    package = anchor["amount"], anchor["amount_unit"]
    if (data["uom"] != "шт" or not parsed_title
            or variant_name_tokens(parsed_title, package) != variant_name_tokens(anchor["name"], package)):
        return "variant_unverified", None, None
    actual_package = amount_from_name(parsed_title)
    if actual_package[0] is None:
        return "read_failed", None, None
    if actual_package != package:
        return "variant_unverified", None, None
    return "verified", parsed_title, data


def pause_access(queue, failure):
    pause = max(time.time() + CURSOR_FAILURE_COOLDOWN, failure.get("retry_after", 0))
    queue.pause_source(SOURCE, pause)
    return {"status": failure["code"], "failure_scope": "source", "read_failure": failure, "retry_after": pause}


async def photo_for_card(http, data):
    urls = list(dict.fromkeys(url for value in x5_image_urls(data) if (url := image_url(SOURCE, value))))[:2]
    retry = False
    for url in urls:
        photo = await verify_photo(http, SOURCE, url)
        if photo["state"] == "working":
            return photo, False
        retry |= photo["state"] == "unverified"
    return None, retry


async def read_saved_batch(reader, queue, queue_id, generation, records, store, request, counts):
    try:
        directory = await reader.store_payload(request)
        stores, _ = reader.parse_stores(directory, request)
        if len(stores) != 1 or not same_branch(stores[0], store):
            return {"status": "context_unverified", "failure_scope": "branch"}
    except (httpx.HTTPStatusError, NetworkBlocked, NeedsLogin) as error:
        if failure := x5_access_failure(error, "locator"):
            return pause_access(queue, failure)
        return {"status": "catalog_read_failed", "failure_scope": "branch"}
    except (ValueError, KeyError, TypeError):
        return {"status": "context_unverified", "failure_scope": "branch"}

    for record in records:
        anchor = record["anchor"]
        endpoint = f"{reader.catalog_base}/catalog/v2/stores/{store.id}/products/{anchor['sku']}"
        detail = {"identity": list(x5_detail_identity(anchor)), "source_url": endpoint}
        try:
            data = await reader.get(endpoint, mode="store", include_restrict="true")
        except (httpx.HTTPStatusError, NetworkBlocked, NeedsLogin, httpx.TransportError) as error:
            counts["attempted"] += 1
            detail.update(state="read_failed", observed_at=now())
            if not queue.save_x5_detail(queue_id, generation, record, detail):
                return {"status": "catalog_generation_changed"}
            if failure := x5_access_failure(error, "detail"):
                return pause_access(queue, failure)
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (404, 410):
                continue
            return {"status": "catalog_read_failed", "failure_scope": "branch"}
        counts["attempted"] += 1
        state, title, data = exact_detail(anchor, data)
        detail.update(state=state, observed_at=now())
        if state != "verified":
            if not queue.save_x5_detail(queue_id, generation, record, detail):
                return {"status": "catalog_generation_changed"}
            if state == "context_unverified":
                return {"status": state, "failure_scope": "branch"}
            continue

        nutrition = native_nutrition(data).model_dump(
            include={"basis", "kcal", "protein", "fat", "carbs", "fiber"}, exclude_none=True)
        detail.update(verified_name=title, fields_retry=True)
        if nutrition["basis"] in ("100g", "100ml") and len(nutrition) > 1:
            detail["nutrition"] = nutrition
            basis = data.get('_published_label_basis')
            if isinstance(basis,dict) and basis.get('basis') == nutrition['basis']:
                detail['basis_source_url'] = basis.get('evidence_url')
        # A cancellation during the separately budgeted photo read must keep the actual label.
        if not queue.save_x5_detail(queue_id, generation, record, detail):
            return {"status": "catalog_generation_changed"}
        counts["verified"] += 1
        try:
            photo, retry = await photo_for_card(reader.t.http, data)
        except (httpx.HTTPStatusError, NetworkBlocked) as error:
            if failure := x5_access_failure(error, "photo"):
                return pause_access(queue, failure)
            return {"status": "photo_read_unverified", "failure_scope": "branch"}
        except (httpx.TimeoutException, TimeoutError):
            return {"status": "photo_read_unverified", "failure_scope": "branch"}
        detail.update(fields_checked=not retry, fields_retry=retry)
        if photo is not None:
            detail["photo"] = photo
        if not queue.save_x5_detail(queue_id, generation, record, detail):
            return {"status": "catalog_generation_changed"}
    return {"status": "fields_observed"}


async def audit_fields(engine, queue_id, limit, *, expected_generation, budget_seconds,
                       expected_last_attempt=None, idle_only=False):
    from .background_maintenance import read_status

    if not source_policy(SOURCE)["search_allowed"] or not sales_scope_allowed(SOURCE, "direct"):
        return {"status": "excluded_channel"}
    if idle_only and (engine.search_lock.busy or engine.search_lock.has_waiters):
        return {"status": "busy"}
    counts = {"attempted": 0, "verified": 0}
    queue = engine.catalog_queue
    async with engine.search_lock:
        try:
            row = queue.get(queue_id)
        except ValueError:
            return {"status": "cursor_expired"}
        if row["source"] != SOURCE or cursor_channel(row["state"]) != "direct":
            return {"status": "x5_address_cursor_required"}
        if (row.get("x5_detail_generation") != expected_generation
                or expected_last_attempt is not None and row["last_attempt"] != expected_last_attempt):
            return {"status": "catalog_generation_changed"}
        pause = max(queue.source_retry_after(SOURCE), row.get("retry_after", 0),
                    read_status(engine.transport.runtime).get("source_paused_until", {}).get(SOURCE, 0))
        if pause > time.time():
            return {"status": "backoff", "failure_scope": "source", "retry_after": pause}
        selected = queue.select_x5_details(queue_id, limit)
        if selected and selected.get("status") == "index_day_changed":
            return {"status": "index_day_changed", "field_audit": counts}
        if not selected or selected["generation"] != expected_generation:
            return {"status": "catalog_generation_changed"}
        if not selected["records"]:
            if retry_after := selected.get("retry_after"):
                return {"status": "backoff", "failure_scope": "branch", "retry_after": retry_after}
            return {"status": "no_fields_ready", "field_audit": counts}
        if (budget := current_budget.get()) and budget.remaining() < 2:
            return {"status": "request_budget", "field_audit": counts}
        store = Store.model_validate(selected["store"])
        request = SearchRequest.model_validate(row["request"]).model_copy(
            update={"pyaterochka_store": store.id, "sources": [SOURCE]})
        reader = BackgroundX5(engine.transport)

        async def operation(active):
            return await read_saved_batch(active, queue, queue_id, expected_generation, selected["records"],
                                          store, request, counts)

        try:
            async with asyncio.timeout(budget_seconds):
                result = await reader.operation(request, operation)
        except BudgetExceeded:
            result = {"status": "request_budget"}
        except TimeoutError:
            result = {"status": "time_limit"}
        except (httpx.TransportError, ValueError):
            result = {"status": "catalog_read_failed", "failure_scope": "branch"}
        if isinstance(result, SourceResult):
            status = result.error_code or result.status
            if status in ACCESS_STOPS:
                details = {"stage": "access", "code": status}
                if type(result.browser_evidence.get("http_status")) is int:
                    details["http_status"] = result.browser_evidence["http_status"]
                result = pause_access(queue, details)
            else:
                result = {"status": status, **{key: result.browser_evidence[key]
                           for key in ("failure_scope", "retry_after") if key in result.browser_evidence}}
        try:
            current = queue.get(queue_id)
        except ValueError:
            return {"status": "catalog_generation_changed", "field_audit": counts}
        summaries = queue.x5_detail_progress([current])
        return {**result, "field_audit": counts, "field_coverage": summaries[0] if summaries else {},
                "store_id": store.id}
