import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from grocery import perekrestok_catalog as catalog
from grocery.catalog_queue import CatalogQueue
from grocery.engine import Engine
from grocery.models import SearchRequest
from grocery.perekrestok_progress import import_category_pass
from tests.test_magnolia_category import category_api, continue_category
from tests.test_perekrestok_category_progress import (
    CATEGORY_ID,
    FIRST_PRODUCT,
    LAST_PRODUCT,
    STORE_ID,
    block_external_http,
    category_report,
    persisted_progress,
)


SCOPE = "selected_store_category_feed"
TITLE = "Раздел №117"


async def category_windows(monkeypatch):
    report = await category_report(monkeypatch)
    opening, tail = report["pages"]
    prefix = report | {"pages": [opening], "unique_skus_returned": 48, "end_of_feed_reported": False}
    suffix = report | {"pages": [tail], "unique_skus_returned": 3, "checked_boundary_page": 1,
                       "prior_sku_ids": sorted(opening["sku_rows"])}
    return prefix, suffix


def only_category(queue):
    row, = [row for row in queue.rows() if row["state"].get("scope") == SCOPE]
    return row


def raw_category(runtime):
    row, = [row for _, data in persisted_progress(runtime) if (row := json.loads(data))["scope"] == SCOPE]
    return row


def mock_category_read(monkeypatch, opening, response, *, from_start=False):
    calls = []

    async def inspect_category(transport, store_id, *, category_id, previous=None, max_requests, **kwargs):
        calls.append((store_id, category_id, max_requests))
        assert store_id == STORE_ID and category_id == CATEGORY_ID
        if from_start:
            assert previous is None and max_requests == 6
        else:
            assert max_requests == 7 and previous["selected_sap_id"] == "2017"
            assert previous["selected_store"]["address"] == opening["selected_store"]["address"]
            ordered = opening["pages"][0]["sku_rows"]
            assert catalog.saved_category_boundary(previous, STORE_ID, CATEGORY_ID) == (1, ordered, set(ordered))
        return deepcopy(response)

    async def forbid_worker(*args, **kwargs):
        pytest.fail("Category continuation must use the mocked addressed category reader")

    monkeypatch.setattr(catalog, "inspect_catalog", inspect_category)
    monkeypatch.setattr(catalog.Perekrestok, "with_worker", forbid_worker)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(('status', 'reason'), [(503, 'catalog_layout_unverified'), (403, 'http_forbidden')])
async def test_menu_job_keeps_safe_startup_evidence_and_respects_pause(tmp_path, monkeypatch, status, reason):
    (tmp_path/'background-x5.json').write_text(json.dumps({
        'enabled': True, 'python': 'fixture-python', 'browser': 'fixture-browser',
    }))
    launches = []

    async def spawn(*args, **kwargs):
        launches.append(args)
        return SimpleNamespace()

    async def receive(self, timeout):
        return {'ready': False, 'error': 'bootstrap_incomplete', 'navigation_status': 200,
                'bootstrap_status': [200, 'private-fixture-sentinel', status, 700, False],
                'trace': {'api_requests': 2, 'api_responses': 2, 'script_failures': 1, 'script_responses': False,
                          'page_errors': -1, 'request_failures': 0, 'auth_present': False, 'same_origin': True,
                          'customer_api_versions': ['1.4.1.0', '1.4.1.0', '1.5', 'private-fixture-sentinel'],
                          'url': 'https://www.perekrestok.ru/?secret=private-fixture-sentinel'},
                'headers': {'auth': 'private-fixture-sentinel'}}

    async def close(self):
        pass

    monkeypatch.setattr(catalog.Perekrestok, 'receive', receive)
    monkeypatch.setattr(catalog.Perekrestok, 'close', close)
    monkeypatch.setattr('grocery.perekrestok.asyncio.create_subprocess_exec', spawn)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            async def submit(seconds):
                reply = (await api.post('/api/catalog-queue/continue', json={
                    'perekrestok_menu': {'store_id': STORE_ID}, 'max_requests': 5, 'budget_seconds': seconds,
                })).raise_for_status().json()
                async with asyncio.timeout(10):
                    while reply.get('status') == 'running':
                        reply = (await api.get(f"/api/catalog-queue/jobs/{reply['job_id']}")).raise_for_status().json()
                return reply

            failure = await submit(45)
            retry = await submit(46)
            assert failure['status'] == reason and failure['failure_scope'] == 'source'
            assert failure['startup'] == {'error': 'bootstrap_incomplete', 'navigation_status': 200,
                                          'bootstrap_status': [200, status],
                                          'trace': {'api_requests': 2, 'api_responses': 2, 'script_failures': 1,
                                                    'request_failures': 0, 'auth_present': False, 'same_origin': True,
                                                    'customer_api_versions': ['1.4.1.0', '1.5']}}
            assert failure.get('http_status') == (403 if status == 403 else None)
            assert failure['request_budget']['used'] == 0
            assert 'private-fixture-sentinel' not in json.dumps(failure)
            assert retry['status'] == 'backoff' and retry['retry_after'] >= failure['retry_after']
            assert len(launches) == 1
            assert engine.catalog_queue.perekrestok_menu(STORE_ID) is None
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_open_category_resumes_after_reopen_and_keeps_addressed_evidence(tmp_path, monkeypatch):
    opening, tail = await category_windows(monkeypatch)
    import_category_pass(tmp_path, opening, STORE_ID)
    queue = CatalogQueue(tmp_path)
    category = only_category(queue)
    assert category["state"]["query"] == TITLE and category["state"]["next_offset"] == 48
    assert SearchRequest.model_validate(category["request"]).sources == ["perekrestok"]

    text_request = SearchRequest(query=TITLE, sources=["perekrestok"])
    text_state = {"source": "perekrestok", "query": TITLE, "store": category["state"]["store"],
                  "sap_id": "2017", "page": 1, "next_page": 1, "next_detail_offset": 1,
                  "product_ids": ["6000001", "6000002"], "processed_product_ids": ["6000001"]}
    text = queue.get(queue.record(text_request, text_state)["id"])
    assert text["id"] != category["id"]

    before = raw_category(tmp_path)
    assert before["next_offset"] == 48 and len(before["ids"]) == 48
    calls = mock_category_read(monkeypatch, opening, tail)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api, category)
            reply = (await api.get("/api/catalog-progress")).raise_for_status().json()
        saved = only_category(engine.catalog_queue)
        assert saved["id"] == category["id"] and saved["status"] == "complete"
        assert saved["state"]["next_offset"] is None
        assert engine.catalog_queue.get(text["id"]) == text
    finally:
        await engine.transport.close()

    assert calls == [(STORE_ID, CATEGORY_ID, 7)]
    assert (result["status"], result["pages_read"], result["next_position"]) == ("continued", 1, None)
    after = raw_category(tmp_path)
    assert len(after["ids"]) == 51 and after["pages"] == 2
    for field in ("sku_prices", "sku_card_observations", "variant_anchors"):
        assert after[field][FIRST_PRODUCT] == before[field][FIRST_PRODUCT]
        assert after[field][LAST_PRODUCT]["observed_at"] == tail["pages"][0]["observed_at"]
    assert after["sku_prices"][LAST_PRODUCT]["price_rub"] == 59.99
    assert after["sku_card_observations"][LAST_PRODUCT]["published_availability"] == "in_stock"
    assert after["variant_anchors"][LAST_PRODUCT]["name"] == tail["pages"][0]["offers"][0]["name"]

    public, = [row for row in reply["passes"] if row["scope"] == SCOPE]
    assert public["end_reached"] is True and public["complete"] is False
    assert public["total"] is None and public["percent"] is None and public["full_assortment_verified"] is False
    assert public["catalog_field_coverage"]["price"] == public["catalog_field_coverage"]["availability"] == {
        "confirmed": 2, "total": 51,
    }
    assert public["catalog_field_coverage"]["exact_name"] == {"confirmed": 51, "total": 51}


@pytest.mark.asyncio
async def test_changed_category_boundary_does_not_append_or_discard_saved_evidence(tmp_path, monkeypatch):
    opening, _ = await category_windows(monkeypatch)
    import_category_pass(tmp_path, opening, STORE_ID)
    attempt = only_category(CatalogQueue(tmp_path))
    before = raw_category(tmp_path)
    calls = mock_category_read(monkeypatch, opening, {
        "source": "perekrestok", "status": "partial", "scope": SCOPE, "error_code": "category_page_changed",
        "checked_boundary_page": 1, "full_assortment_verified": False,
    })
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api, attempt)
        assert raw_category(tmp_path) == before
        assert only_category(engine.catalog_queue)["state"]["next_offset"] == 0
    finally:
        await engine.transport.close()
    assert calls == [(STORE_ID, CATEGORY_ID, 7)]
    assert (result["status"], result["pages_read"], result["next_position"]) == ("index_restarted", 0, 0)


@pytest.mark.asyncio
async def test_access_denial_pauses_queue_and_reimport_does_not_retry(tmp_path, monkeypatch):
    opening, _ = await category_windows(monkeypatch)
    import_category_pass(tmp_path, opening, STORE_ID)
    attempt = only_category(CatalogQueue(tmp_path))
    before = raw_category(tmp_path)
    calls = mock_category_read(monkeypatch, opening, {
        "source": "perekrestok", "status": "network_blocked", "error_code": "http_forbidden",
        "failure_scope": "source", "http_status": 403,
    })
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api, attempt)
            import_category_pass(tmp_path, opening, STORE_ID)
            paused = only_category(engine.catalog_queue)
            again = await continue_category(api, paused)
        assert raw_category(tmp_path) == before
    finally:
        await engine.transport.close()
    assert calls == [(STORE_ID, CATEGORY_ID, 7)]
    assert result["status"] == "http_forbidden" and result["failure_scope"] == "source"
    assert result["http_status"] == 403
    assert paused["status"] == "paused" and paused["state"]["next_offset"] == 48
    assert again["status"] == "backoff" and again["retry_after"] == result["retry_after"]


@pytest.mark.asyncio
async def test_previous_day_starts_a_fresh_category_without_reusing_old_quotes(tmp_path, monkeypatch):
    fresh, _ = await category_windows(monkeypatch)
    old = deepcopy(fresh)
    page = old["pages"][0]
    old_stamp = (datetime.fromisoformat(page["observed_at"]) - timedelta(days=2)).isoformat()
    page["observed_at"] = old_stamp
    old["category_head"] = catalog.category_head(STORE_ID,"2017",CATEGORY_ID,page["sku_rows"],old_stamp)
    page["offers"][0].update(price_rub=39.99, observed_at=old_stamp, stock_observed_at=old_stamp)
    page["product_observations"][0]["stock_observed_at"] = old_stamp
    import_category_pass(tmp_path, old, STORE_ID)
    attempt = only_category(CatalogQueue(tmp_path))
    assert raw_category(tmp_path)["sku_prices"][FIRST_PRODUCT]["observed_at"] == old_stamp
    calls = mock_category_read(monkeypatch, old, fresh, from_start=True)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api, attempt)
        assert only_category(engine.catalog_queue)["state"]["next_offset"] == 48
    finally:
        await engine.transport.close()
    assert calls == [(STORE_ID, CATEGORY_ID, 6)]
    assert (result["status"], result["pages_read"], result["next_position"]) == ("continued", 1, 48)
    saved = raw_category(tmp_path)
    assert saved["pages"] == 1 and len(saved["ids"]) == 48
    quote = saved["sku_prices"][FIRST_PRODUCT]
    assert quote["price_rub"] == 49.99 and quote["observed_at"] == fresh["pages"][0]["observed_at"]
