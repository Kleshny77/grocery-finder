"""Refresh exact saved products in Globus's verified guest store context."""

from collections import defaultdict
from math import isfinite
from uuid import uuid4

import httpx

from .budget import BudgetExceeded
from .globus_catalog import SKU
from .globus_nutrition import CHECKPOINT_SIZE, DETAIL_ROUTE, DETAIL_SCOPE, label_title, parse_nutrition
from .globus_prices import has_weight_fields, weight_display
from .models import now
from .normalize import assorted_product
from .preferences import sales_scope_allowed
from .product_links import globus_product_path
from .providers import Globus
from .ranking import normalized_address
from .transport import NeedsLogin, NetworkBlocked


ACCESS_STOPS = {401, 403, 429}


def _access_failure(error):
    return error.response.status_code in ACCESS_STOPS or "Retry-After" in error.response.headers


async def _read_product(reader, headers, store, old, path, *, allow_loyalty):
    sku = old.catalog_product_id
    url = reader.base + DETAIL_ROUTE
    try:
        body = await reader.t.json(url, method="POST", headers=headers, json={"id": sku, "url": path},
                                   follow_redirects=False)
    except httpx.HTTPStatusError as error:
        if _access_failure(error):
            raise
        return None, "product_page_missing" if error.response.status_code == 404 else "error"
    data = body.get("data") if isinstance(body, dict) and not body.get("errors") else None
    product = data.get("product") if isinstance(data, dict) else None
    if not isinstance(product, dict):
        return None, "unconfirmed"
    returned_sku, name = product.get("id"), product.get("name")
    if (type(returned_sku) not in (str, int) or str(returned_sku) != sku
            or globus_product_path(product.get("url")) != path or not isinstance(name, str)
            or label_title(name) != label_title(old.name)):
        return None, "identity_changed"

    weighted = has_weight_fields(product)
    display = weight_display(product) if weighted else reader.package_display_price(product)
    if not display:
        return None, "unconfirmed"
    stamp = now()
    current = reader.storefront_offer(product, store, stamp, allow_loyalty=allow_loyalty and old.requires_loyalty,
                                      fulfillment=old.fulfillment, source_route=DETAIL_ROUTE)
    if (current is None or current.price_is_reference_only or not isfinite(current.price_rub)
            or current.price_rub <= 0 or current.price_basis != ("kg" if weighted else "package")):
        return None, "unconfirmed"
    if label_title(current.name) != label_title(name):
        return None, "identity_changed"
    if label := parse_nutrition(product):
        current.nutrition = label
        current.metrics["nutrition_observation"] = {"scope": DETAIL_SCOPE, "source_url": url,
                                                    "observed_at": stamp, "cache_hit": False}
    return current, "unconfirmed"


async def read_saved(transport, request, pairs, results):
    """Publish each group only after the publisher confirms its selected store again."""
    from .continuation import same_branch

    candidates = []
    for index, old in pairs:
        sku, path = old.catalog_product_id, globus_product_path(old.url)
        if (old.source != "globus" or old.sales_channel != "direct" or not sales_scope_allowed(old.source, old.sales_channel)
                or not old.store or not old.store_context_verified or not old.store.id.isdecimal()
                or not normalized_address(old.store.address)
                or old.fulfillment not in {"pickup", "catalog"} or not sku or sku == "0" or not SKU.fullmatch(sku)
                or old.id != sku or not path or not label_title(old.name) or assorted_product(old.name)):
            results[index] = (None, "not_supported")
        else:
            candidates.append((index, old, path))
    if not candidates:
        return

    reader = Globus(transport)
    headers = {"X-App-Id": str(uuid4())}
    try:
        directory = defaultdict(list)
        for store in await reader.read_directory(request, headers):
            directory[store.id].append(store)
        by_store = defaultdict(list)
        for index, old, path in candidates:
            matches = directory[old.store.id]
            if len(matches) != 1 or not same_branch(matches[0], old.store):
                results[index] = (None, "context_changed")
            else:
                by_store[old.store.id].append((index, old, path))
        if not by_store:
            return

        await reader.guest_context(headers, allow_new=True)
        for store_id, items in by_store.items():
            store, = directory[store_id]
            await reader.select_store_context(headers, store.id)
            for start in range(0, len(items), CHECKPOINT_SIZE):
                checked = {}
                for index, old, path in items[start:start + CHECKPOINT_SIZE]:
                    checked[index] = await _read_product(reader, headers, store, old, path,
                                                         allow_loyalty=request.allow_loyalty)
                await reader.confirm_store_context(headers, store.id)
                results.update(checked)
        return
    except httpx.HTTPStatusError as error:
        status = "network_blocked" if _access_failure(error) else "error"
    except (NeedsLogin, NetworkBlocked):
        status = "network_blocked"
    except BudgetExceeded:
        status = "budget_exhausted"
    except (PermissionError, ValueError):
        status = "context_changed"
    except httpx.RequestError:
        status = "error"
    for index, _, _ in candidates:
        results.setdefault(index, (None, status))
