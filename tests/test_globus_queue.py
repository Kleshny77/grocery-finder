import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import time
from zoneinfo import ZoneInfo

import pytest

from grocery.budget import consume
from grocery.engine import Engine
from grocery import globus_catalog
from tests.test_globus_catalog import CatalogTransport, PATH
from tests.test_magnolia_category import category_api


STORE_ID = "5017"
ADDRESS = "Москва, Контрольная улица, 9"
LOCATION = {"address": ADDRESS, "latitude": 55.8, "longitude": 37.7, "radius_m": 100}
PROMOTION_PATH = "/catalog/akcii-20/"
PROMOTION_CHILD_PATH = PROMOTION_PATH + "skidki-21/"


class GlobusQueueTransport(CatalogTransport):
    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        if url.endswith("/header"):
            consume()
            assert self.selected and headers["X-App-Id"] in self.app_ids
            assert method == "POST" and json == {"include": ["dropdown", "menu"]}
            assert kwargs["follow_redirects"] is False
            self.calls.append(("header", method, deepcopy(json)))
            return {"data": {"menu": {"catalog": [
                {"id": 117, "name": "Контрольная категория", "url": PATH},
                {"id": 20, "name": "Акции", "url": PROMOTION_PATH, "categories": [
                    {"id": 21, "name": "Скидки", "url": PROMOTION_CHILD_PATH},
                ]},
            ]}}}
        payload = await super().json(url, method=method, headers=headers, json=json, **kwargs)
        if url.endswith("/directories/stores"):
            payload["data"]["stores"][0].update(
                full_addr=ADDRESS, location={"latitude": LOCATION["latitude"], "longitude": LOCATION["longitude"]},
            )
        return payload


def storefront_states(page, data):
    items = data["products"]["items"]
    for product in items[1:]:
        product["state_id"] = 1
    if page == 2:
        items[0].update(state_id=2, active=False)


def swap_opening_rows(page, data):
    assert page == 1
    items = data["products"]["items"]
    items[0], items[1] = items[1], items[0]


async def submit(api, *, requests, **body):
    async with asyncio.timeout(10):
        result = (await api.post("/api/catalog-queue/continue", json={
            "max_requests": requests, "budget_seconds": 25, "max_pages": 1, **body,
        })).raise_for_status().json()
        while result.get("status") == "running":
            result = (await api.get(f"/api/catalog-queue/jobs/{result['job_id']}")).raise_for_status().json()
        return result


async def plan(api, *, paths=(PATH,)):
    selection = {"store_id": STORE_ID, "location": LOCATION}
    if paths is not None:
        selection["paths"] = list(paths)
    return await submit(api, requests=6, globus_categories=selection)


async def progress(api):
    return (await api.get("/api/catalog-progress", params={
        "globus_store_id": STORE_ID,
    })).raise_for_status().json()


def observed_prices(engine):
    with engine.price_history.connect() as db:
        rows = db.execute("SELECT identity, observed, price FROM prices").fetchall()
    prices = {key: (observed, price) for key, observed, price in rows}
    assert len(prices) == len(rows)
    return prices


async def first_pass(api, engine, transport):
    registered = await plan(api)
    assert registered["status"] == "categories_queued"
    assert registered["request_budget"]["used"] == len(transport.calls) == 6
    assert transport.list_pages == []
    category, = registered["categories"]
    assert category["path"] == PATH and category["status"] == "pending"
    queue_id = category["queue_id"]
    row = engine.catalog_queue.get(queue_id)
    result = await submit(api, requests=6, queue_id=queue_id, expected_last_attempt=row["last_attempt"])
    assert result["request_budget"]["used"] == len(transport.calls) - 6 == 6
    assert transport.list_pages == [1]
    assert result["continuation"]["next_position"] == 40
    assert result["continuation"]["exact_prices_on_pages"] == 40
    return engine.catalog_queue.get(queue_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('cross_midnight',[False,True],ids=['same_day','across_midnight'])
async def test_selected_branch_category_continues_after_engine_reopens(tmp_path, monkeypatch, cross_midnight):
    clock = []
    if cross_midnight:
        midnight = datetime.now(ZoneInfo('Europe/Moscow')).replace(hour=0,minute=0,second=0,microsecond=0)
        clock.append(midnight.timestamp()-2)
        monkeypatch.setattr(time,'time',lambda:clock[0])
        monkeypatch.setattr(globus_catalog,'now',lambda:datetime.fromtimestamp(clock[0],timezone.utc).isoformat())
    initial = GlobusQueueTransport(mutate=storefront_states)
    engine = Engine(tmp_path)
    engine.transport.json = initial.json
    try:
        async with category_api(engine) as api:
            row = await first_pass(api, engine, initial)
            saved = (await progress(api))["passes"][0]
            assert saved["total"] == 45 and saved["unique_products_read"] == 40
            assert saved["percent"] == 88.9 and not saved["complete"]
            original_prices = observed_prices(engine)
            assert len(original_prices) == 40
            assert {price for _, price in original_prices.values()} == {109.9}
    finally:
        await engine.transport.close()

    if clock:
        clock[0] += 4
    resumed = GlobusQueueTransport(mutate=storefront_states, price=11990)
    engine = Engine(tmp_path)
    engine.transport.json = resumed.json
    try:
        async with category_api(engine) as api:
            result = await submit(api, requests=7, queue_id=row["id"], expected_last_attempt=row["last_attempt"])
            assert result["request_budget"]["used"] == len(resumed.calls) == 7
            assert resumed.list_pages == [1, 2]
            assert result["continuation"]["next_position"] is None
            assert result["continuation"]["exact_prices_on_pages"] == 5
            assert not result["continuation"]["full_assortment_verified"]
            current = engine.catalog_queue.get(row["id"])
            assert current["status"] == "complete"
            assert current["state"]["globus_generation"] == row["state"]["globus_generation"]

            ledger = await progress(api)
            saved, = ledger["passes"]
            assert saved["scope"] == "published_product_category"
            assert saved["published_category"]["path"] == PATH
            assert saved["total"] == saved["unique_products_read"] == 45
            assert saved["complete"] and saved["percent"] == 100
            assert saved["sku_price_observations"] == {
                "with_saved_price_evidence": 45, "without_saved_price_evidence": 0,
            }
            assert saved["catalog_availability_counts"] == {
                "available": 43, "temporarily_unavailable": 1, "unknown": 1,
            }
            fields = saved["catalog_field_coverage"]
            assert fields["availability"] == {"confirmed": 44, "total": 45}
            assert fields["price"] == fields["exact_name"] == {"confirmed": 45, "total": 45}
            for field in ("working_photo", "nutrition", "complete_card"):
                assert fields[field]["confirmed"] == 0
            assert not saved["physical_shelf_verified"]
            assert not saved["full_assortment_verified"]
            assert not saved["single_retailer_revision_verified"]
            assert ledger["globus_menu"]["unique_catalog_skus_observed"] == 45
            assert ledger["globus_menu"]["entry_statuses"] == {"complete": 1, "grouped_facet_unverified": 2}

            prices = observed_prices(engine)
            assert len(prices) == 45
            assert {key: prices[key] for key in original_prices} == original_prices
            assert {prices[key][1] for key in prices.keys() - original_prices.keys()} == {119.9}
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_boundary", [True, False], ids=["changed_order", "wrong_branch_readback"])
async def test_unverified_continuation_does_not_replace_published_evidence(tmp_path, changed_boundary):
    initial = GlobusQueueTransport(mutate=storefront_states)
    engine = Engine(tmp_path)
    engine.transport.json = initial.json
    try:
        async with category_api(engine) as api:
            row = await first_pass(api, engine, initial)
            original_prices = observed_prices(engine)
            original_fields = (await progress(api))["passes"][0]["catalog_field_coverage"]
    finally:
        await engine.transport.close()

    resumed = GlobusQueueTransport(
        mutate=swap_opening_rows if changed_boundary else storefront_states,
        wrong_after=not changed_boundary,
        price=29990,
    )
    engine = Engine(tmp_path)
    engine.transport.json = resumed.json
    try:
        async with category_api(engine) as api:
            result = await submit(api, requests=7, queue_id=row["id"], expected_last_attempt=row["last_attempt"])
            assert result["pages_read"] == 0
            current = engine.catalog_queue.get(row["id"])["state"]
            assert current["store"] == row["state"]["store"]
            assert current["globus_category"] == row["state"]["globus_category"]
            if changed_boundary:
                assert resumed.list_pages == [1]
                assert result["status"] == "index_restarted"
                assert result["reason"] == "globus_category_boundary_changed"
                assert result["next_position"] == current["next_offset"] == 0
                assert current["globus_generation"] != row["state"]["globus_generation"]
                assert current["seen_ids"] == []
            else:
                assert resumed.list_pages == [1, 2]
                assert result["status"] == "context_changed"
                assert result["read_failure"] == {"stage": "context_after", "code": "context_changed"}
                assert current["globus_generation"] == row["state"]["globus_generation"]
                assert current["next_offset"] == 40 and current["seen_ids"] == row["state"]["seen_ids"]
            saved, = (await progress(api))["passes"]
            assert saved["published_category"]["generation"] == row["state"]["globus_generation"]
            assert saved["total"] == 45 and saved["unique_products_read"] == 40
            assert not saved["complete"]
            assert saved["catalog_field_coverage"] == original_fields
            assert observed_prices(engine) == original_prices
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_grouped_promotion_categories_are_counted_but_not_queued(tmp_path):
    transport = GlobusQueueTransport()
    engine = Engine(tmp_path)
    engine.transport.json = transport.json
    try:
        async with category_api(engine) as api:
            rejected = await plan(api, paths=(PATH, PROMOTION_CHILD_PATH))
            assert rejected["status"] == "globus_grouped_facet_unverified"
            assert engine.catalog_queue.rows() == []
            assert (await progress(api))["globus_menu"] is None

            entire_menu = await plan(api, paths=None)
            assert entire_menu["status"] == "categories_queued"
            assert [category["path"] for category in entire_menu["categories"]] == [PATH]
            menu = (await progress(api))["globus_menu"]
            assert menu["navigation_entries"] == 3
            assert menu["entry_statuses"] == {"pending": 1, "grouped_facet_unverified": 2}
            assert not menu["full_assortment_verified"]
            assert len(transport.calls) == 12 and transport.list_pages == []
    finally:
        await engine.transport.close()
