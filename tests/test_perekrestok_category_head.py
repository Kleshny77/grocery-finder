from copy import deepcopy
import json
import sqlite3

import pytest

from grocery import perekrestok_catalog as catalog
from grocery.budget import BudgetExceeded, consume
from grocery.catalog_queue import CatalogQueue
from grocery.engine import Engine
from grocery.models import SourceResult
from grocery.perekrestok_progress import import_category_pass
from grocery.perekrestok_menu import discover_categories
from grocery.progress import current_job_id
from grocery.shopping_api import PerekrestokMenuRead
from grocery.transport import NetworkBlocked
from tests.test_magnolia_category import category_api, continue_category
from tests.test_perekrestok_category_cursor import only_category, raw_category
from tests.test_perekrestok_category_progress import block_external_http
from tests.test_perekrestok_native import CatalogTreeReader


class CategoryReader(CatalogTreeReader):
    def __init__(self, *, fault=None):
        super().__init__()
        self.fault = fault
        self.feed_pages = []

    async def rpc(self, route, method="GET", body=None):
        if route != "catalog/product/feed":
            value = await super().rpc(route, method, body)
            if route == "user/current" and self.feed_pages and self.fault == "final_context":
                value["shop"]["sapId"] = "OTHER"
            return value
        consume()
        page = body["page"]
        self.feed_pages.append(page)
        assert body == {"filter": {"category": 117}, "page": page, "perPage": 48,
                        "withBestProductReviews": False}
        if page == 1 and self.fault == "head_budget":
            raise BudgetExceeded()
        if page == 1 and self.fault == "head_forbidden":
            raise NetworkBlocked("HTTP 403")
        skus = list(range(7000001 + (page - 1) * 48, min(7000001 + page * 48, 7000101)))
        if page == 1 and self.fault == "changed_head":
            skus[0] = 7000101
        result = {"sapId": "2017", "categoryId": 117,
                "paginator": {"current": page, "step": 48, "nextPageExists": page < 3},
                "items": [{"title": "Творог Тестовый 5% 180 г",
                           "masterData": {"plu": sku, "slug": f"tvorog-{sku}", "unitName": "шт", "quantum": 1000},
                           "priceTag": {"price": 4999}, "balanceState": "few"} for sku in skus]}
        if page == 1 and self.fault == "head_title" or page == 2 and self.fault == "boundary_title":
            result["items"][0]["title"] = "Творог Другой 5% 180 г"
        if page == 1 and self.fault == "head_package":
            result["items"][0]["title"] = "Творог Тестовый 5% 200 г"
        if page == 1 and self.fault == "head_unit" or page == 2 and self.fault == "boundary_unit":
            result["items"][0]["masterData"].update(unit=2,unitName="кг",quantumStep=1000)
        if page == 1 and self.fault == "head_quantum":
            result["items"][0]["masterData"]["quantum"] = 2000
        if page == 1 and self.fault == "head_price_stock":
            result["items"][0].update(priceTag={"price":5999},balanceState="none")
        return result


def install_reader(monkeypatch, fault=None):
    workers = []

    class Worker(CategoryReader):
        def __init__(self, transport):
            super().__init__(fault=fault)
            workers.append(self)

        async def with_worker(self, operation, *, ready_timeout):
            try:
                return await operation()
            except NetworkBlocked:
                return SourceResult(source="perekrestok", status="network_blocked", error_code="http_forbidden",
                                    browser_evidence={"failure_scope":"source", "http_status":403})

        async def close(self):
            pass

    monkeypatch.setattr(catalog, "Perekrestok", Worker)
    return workers


async def seed_category(runtime):
    report = await catalog.read_category_products(CategoryReader(), "410", 117, max_pages=2)
    assert [page["page"] for page in report["pages"]] == [1, 2]
    assert report["end_of_feed_reported"] is False
    import_category_pass(runtime, report, "410")
    return only_category(CatalogQueue(runtime))


async def start_section(api, *, key="perekrestok-start-117", store_id="410", category_id=117):
    return await queue_request(api,key,{"perekrestok_category":{"store_id":store_id,"category_id":category_id},"max_requests":6})


async def queue_request(api, key, body):
    response = await api.post("/api/catalog-queue/continue", headers={"Idempotency-Key":key},
                              json=body)
    result = response.raise_for_status().json()
    job_id = result.get("job_id")
    while result["status"]=="running":
        result = (await api.get(f"/api/catalog-queue/jobs/{job_id}")).raise_for_status().json()
    return result | {"job_id":job_id}


def navigation_worker(monkeypatch, navigation):
    calls = []

    class Worker(CategoryReader):
        async def rpc(self, route, method="GET", body=None):
            calls.append((route,method))
            if route=="catalog":
                consume()
                leaves = [{"category":{"id":key,"title":value}} for key,value in navigation["entries"].items()]
                return {"categories":[{"category":{"id":12,"title":"Молоко, сыр, яйца"},"children":leaves}]}
            result = await super().rpc(route,method,body)
            if (route.startswith("delivery/") or route=="user/current") and result["shop"]["sapId"]=="2017":
                result["shop"]["sapId"] = navigation["sap"]
            return result

        async def with_worker(self, operation, *, ready_timeout):
            return await operation()

        async def close(self):
            pass

    monkeypatch.setattr(catalog,"Perekrestok",lambda transport:Worker(fault=navigation.get("fault")))
    return calls


@pytest.mark.asyncio
async def test_navigation_candidates_are_queued_and_promoted_by_addressed_feed(tmp_path, monkeypatch):
    navigation = {"sap":"2017","entries":{117:"Творог",153:"Фрукты",167:"Посуда"}}
    calls = navigation_worker(monkeypatch,navigation)
    request = {"perekrestok_menu":{"store_id":"410"},"max_requests":5}
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            found = await queue_request(api,"perekrestok-menu-first-read",request)
            state = (await api.get("/api/catalog-progress?perekrestok_store_id=410")).raise_for_status().json()
            assert found["status"] == "categories_queued" and found["new_candidates"] == 3
            menu = state["perekrestok_menu"]
            assert not state["passes"] and menu["addressed_categories"] == 0
            assert menu["navigation_scope"] == "general_catalog_tree" and not menu["menu_branch_verified"]
            assert all(row["next_position"]==0 and row["last_price_at"] is None for row in state["pending_reads"])
            ids = {row["category_id"]:row["queue_id"] for row in menu["categories"]}
            assert "read_at" not in engine.catalog_queue.get(ids[117])["state"]
            changed = {"sap":"2017","entries":{117:"Творог",153:"Свежие фрукты"}}
            navigation.update(changed)
            repeated = await queue_request(api,"perekrestok-menu-repeat-read",request)
            assert repeated["new_candidates"] == 0 and repeated["menu"]["navigation_candidates"] == 2
            assert engine.catalog_queue.get(ids[153])["state"]["perekrestok_category"]["title"] == "Свежие фрукты"
            before = len(calls)
            absent = await continue_category(api,engine.catalog_queue.get(ids[167]))
            assert absent["status"] == "category_not_in_latest_menu" and len(calls) == before
    finally:
        await engine.transport.close()
    reopened = Engine(tmp_path)
    try:
        before = len(calls)
        token = current_job_id.set(repeated["job_id"])
        try:
            recovered = await discover_categories(reopened,PerekrestokMenuRead(store_id="410"),45)
        finally:
            current_job_id.reset(token)
        assert recovered["status"] == "categories_queued" and recovered["new_candidates"] == 0
        assert len(calls) == before
        async with category_api(reopened) as api:
            row = reopened.catalog_queue.get(ids[117])
            assert row["id"] in {item["id"] for item in reopened.catalog_queue.rows()}
            first = await continue_category(api,row)
            assert first["status"] == "started" and first["queue_id"] == ids[117]
            assert first["next_position"] == 48
            proof = raw_category(tmp_path)
            duplicate = await start_section(api)
            assert duplicate["status"] == "already_started" and duplicate["request_budget"]["used"] == 0
            state = (await api.get("/api/catalog-progress?perekrestok_store_id=410")).raise_for_status().json()
            assert state["perekrestok_menu"]["addressed_categories"] == 1
            assert len(state["passes"]) == 1 and state["passes"][0]["unique_products_read"] == 48
            navigation["sap"] = "NEXT"
            remapped = await queue_request(api,"perekrestok-menu-changed-sap",request)
            new_id = next(item["queue_id"] for item in remapped["menu"]["categories"] if item["category_id"]==117)
            assert new_id != ids[117] and remapped["menu"]["addressed_categories"] == 0
            before = len(calls)
            invalidated = await continue_category(api,reopened.catalog_queue.get(ids[117]))
            assert invalidated["status"] == "category_not_in_latest_menu" and len(calls) == before
        assert raw_category(tmp_path) == proof
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
async def test_menu_recheck_keeps_candidate_backoff_after_bad_address(tmp_path, monkeypatch):
    navigation = {"sap":"2017","entries":{117:"Творог"}}
    calls = navigation_worker(monkeypatch,navigation)
    request = {"perekrestok_menu":{"store_id":"410"},"max_requests":5}
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            found = await queue_request(api,"perekrestok-menu-before-failure",request)
            identifier = found["menu"]["categories"][0]["queue_id"]
            navigation["fault"] = "final_context"
            rejected = await continue_category(api,engine.catalog_queue.get(identifier))
            assert rejected["status"] == "context_unverified"
            assert engine.catalog_queue.source_retry_after("perekrestok") == 0
            saved = engine.catalog_queue.get(identifier)
            assert saved["status"] == "paused" and saved["retry_after"] == rejected["retry_after"]
            checked = await queue_request(api,"perekrestok-menu-failure-repeat",request)
            assert checked["new_candidates"] == 0
            again = engine.catalog_queue.get(identifier)
            assert again["retry_after"] == saved["retry_after"] and again["last_attempt"] == saved["last_attempt"]
            before = len(calls)
            skipped = await continue_category(api,again)
            assert skipped["status"] == "backoff" and len(calls) == before
            public = (await api.get("/api/catalog-progress?perekrestok_store_id=410")).raise_for_status().json()
        assert not public["passes"] and public["perekrestok_menu"]["addressed_categories"] == 0
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_api_starts_first_page_and_resumes_after_reopen(tmp_path, monkeypatch):
    workers = install_reader(monkeypatch)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            initial = await start_section(api)
        first_page = raw_category(tmp_path)
        assert initial["status"] == "started" and initial["next_position"] == 48
        assert initial["request_budget"]["used"] == 5
        assert initial["read_skus"] == len(first_page["ids"]) == 48
    finally:
        await engine.transport.close()

    reopened = Engine(tmp_path)
    try:
        async with category_api(reopened) as api:
            replay = await start_section(api)
            assert replay == initial
            conflict = await api.post("/api/catalog-queue/continue",
                headers={"Idempotency-Key":"perekrestok-start-117"},
                json={"perekrestok_category":{"store_id":"410","category_id":118},"max_requests":6})
            assert conflict.status_code == 409
            row = only_category(reopened.catalog_queue)
            assert row["id"] == initial["queue_id"] and raw_category(tmp_path) == first_page
            second = await continue_category(api,row)
            assert second["next_position"] == 96
            duplicate = await start_section(api,key="perekrestok-resume-duplicate")
            assert duplicate["status"] == "already_started" and duplicate["request_budget"]["used"] == 0
            assert duplicate["queue_id"] == initial["queue_id"] and duplicate["next_position"] == 96
            terminal = await continue_category(api,only_category(reopened.catalog_queue))
            summary = (await api.get("/api/catalog-progress")).raise_for_status().json()
        assert terminal["status"] == "continued" and terminal["next_position"] is None
        public, = [entry for entry in summary["passes"] if entry["scope"]=="selected_store_category_feed"]
        assert public["unique_products_read"] == 100 and public["end_reached"]
        assert public["total"] is None and not public["full_assortment_verified"]
        assert all(raw_category(tmp_path)["sku_prices"][sku]==price for sku,price in first_page["sku_prices"].items())
    finally:
        await reopened.transport.close()
    assert [worker.feed_pages for worker in workers] == [[1],[1,2],[2,3,1]]


@pytest.mark.asyncio
async def test_first_page_does_not_replace_category_saved_during_read(tmp_path, monkeypatch):
    reader = CategoryReader()
    initial = await catalog.read_category_products(reader,"410",117,max_pages=1)

    async def raced_read(*args, **kwargs):
        assert kwargs["max_requests"] == 6
        await seed_category(tmp_path)
        return initial

    monkeypatch.setattr(catalog,"inspect_catalog",raced_read)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            response = await start_section(api)
        saved = only_category(engine.catalog_queue)
        assert response["status"] == "already_started" and response["queue_id"] == saved["id"]
        assert response["next_position"] == 96
        assert len(raw_category(tmp_path)["ids"]) == 96
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["source","branch"])
async def test_cold_start_preserves_access_pause_without_fake_progress(tmp_path, monkeypatch, scope):
    calls = []

    async def blocked(transport, store_id, **kwargs):
        calls.append(store_id)
        return {"source":"perekrestok","status":"network_blocked","error_code":"http_forbidden",
                "failure_scope":scope,"http_status":403}

    monkeypatch.setattr(catalog,"inspect_catalog",blocked)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            denied = await start_section(api)
        assert denied["status"] == "http_forbidden" and denied["failure_scope"] == scope
        assert not engine.catalog_queue.rows()
    finally:
        await engine.transport.close()

    reopened = Engine(tmp_path)
    try:
        async with category_api(reopened) as api:
            same_branch = await start_section(api,key="perekrestok-second-attempt",category_id=118)
            other_branch = await start_section(api,key="perekrestok-other-branch",store_id="998")
            public = (await api.get("/api/catalog-progress")).raise_for_status().json()
        assert same_branch["status"] == "backoff" and same_branch["retry_after"] == denied["retry_after"]
        assert same_branch["request_budget"]["used"] == 0
        assert other_branch["status"] == ("backoff" if scope=="source" else "http_forbidden")
        assert not public["passes"] and not reopened.catalog_queue.rows()
    finally:
        await reopened.transport.close()
    assert calls == (["410"] if scope=="source" else ["410","998"])


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "changed_head", "head_budget", "head_forbidden", "final_context"])
async def test_terminal_category_checks_original_head_before_committing_tail(tmp_path, monkeypatch, fault):
    initial = await seed_category(tmp_path)
    before = raw_category(tmp_path)
    head = deepcopy(initial["state"]["perekrestok_category"]["head"])
    workers = install_reader(monkeypatch, fault)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api, initial)
            public = (await api.get("/api/catalog-progress")).raise_for_status().json()
        saved = only_category(engine.catalog_queue)
        if fault is None:
            assert result["status"] == "continued" and saved["state"]["next_offset"] is None
            after = raw_category(tmp_path)
            assert len(after["ids"]) == 100 and after["end_reached"] is True
            assert after["total"] is None and after["complete"] is False
            assert saved["state"]["perekrestok_category"]["head"]["generation"] == head["generation"]
            assert saved["state"]["perekrestok_category"]["head"]["rechecked_at"]
            for sku, price in before["sku_prices"].items():
                assert after["sku_prices"][sku] == price
        else:
            assert raw_category(tmp_path) == before
            if fault == "changed_head":
                assert result["status"] == "index_restarted" and saved["state"]["next_offset"] == 0
            elif fault == "head_budget":
                assert result["status"] == "request_budget" and saved["state"] == initial["state"]
            else:
                assert saved["state"] == initial["state"] and saved["status"] == "paused"
                assert result["status"] == ("http_forbidden" if fault == "head_forbidden" else "context_unverified")
            assert "7000097" not in before["ids"]
        assert workers[0].feed_pages == [2, 3, 1]
        assert not any(row.get("full_assortment_verified") for row in public["passes"])
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_head_budget_interruption_resumes_same_terminal_window_after_reopen(tmp_path, monkeypatch):
    initial = await seed_category(tmp_path)
    before = raw_category(tmp_path)
    install_reader(monkeypatch, "head_budget")
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            reply = await continue_category(api, initial)
        assert reply["status"] == "request_budget" and raw_category(tmp_path) == before
    finally:
        await engine.transport.close()
    workers = install_reader(monkeypatch)
    reopened = Engine(tmp_path)
    try:
        async with category_api(reopened) as api:
            reply = await continue_category(api, only_category(reopened.catalog_queue))
        assert reply["status"] == "continued" and workers[0].feed_pages == [2, 3, 1]
        after = raw_category(tmp_path)
        assert len(after["ids"]) == 100
        assert all(after["sku_prices"][sku] == price for sku,price in before["sku_prices"].items())
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
async def test_legacy_cursor_without_original_head_restarts_without_reading_or_overwriting_prices(tmp_path, monkeypatch):
    initial = await seed_category(tmp_path)
    queue = CatalogQueue(tmp_path)
    initial["state"]["perekrestok_category"].pop("head")
    initial["state"]["perekrestok_category"].pop("generation")
    with sqlite3.connect(queue.path) as db:
        db.execute("UPDATE cursors SET data=? WHERE id=?", (json.dumps(initial), initial["id"]))
    before = raw_category(tmp_path)
    workers = install_reader(monkeypatch)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            reply = await continue_category(api, initial)
            assert reply["status"] == "index_restarted" and reply["reason"] == "category_head_unverified"
            assert not workers and raw_category(tmp_path) == before
            reset = only_category(engine.catalog_queue)
            assert reset["state"]["next_offset"] == 0
            reply = await continue_category(api, reset)
        assert reply["status"] == "continued" and workers[0].feed_pages == [1]
        assert only_category(engine.catalog_queue)["state"]["perekrestok_category"]["head"]["sku_rows"]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_terminal_first_page_with_unknown_sku_preserves_known_cards_without_claiming_head_check(tmp_path):
    class Reader(CategoryReader):
        async def rpc(self, route, method="GET", body=None):
            data = await super().rpc(route,method,body)
            if route == "catalog/product/feed":
                data["items"] = [data["items"][0], {"title":"Товар без артикула"}]
                data["paginator"]["nextPageExists"] = False
            return data

    reader = Reader()
    report = await catalog.read_category_products(reader,"410",117,max_pages=1)
    assert report["status"] == "observed" and report["end_of_feed_reported"] is True
    assert report["pages"][0]["sku_rows"] == ["7000001",None]
    assert report["category_head"] is None and reader.feed_pages == [1]
    import_category_pass(tmp_path,report,"410")
    saved = raw_category(tmp_path)
    assert saved["ids"] == ["7000001"] and saved["sku_prices"]["7000001"]["price_rub"] == 49.99
    assert "head" not in saved["published_category"] and not saved["complete"]


@pytest.mark.parametrize("pages", [[], None])
def test_saved_head_rejects_missing_pages_without_index_error(pages):
    report = {"pages":pages,"selected_sap_id":"2017",
              "category_head":catalog.category_head("410","2017",117,["7000001"],"2026-12-03T15:00:00Z")}
    with pytest.raises(ValueError,match="category_head_unverified"):
        catalog.saved_category_head(report,"410",117)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,expected_pages", [
    ("head_title",[2,3,1]), ("head_package",[2,3,1]), ("head_unit",[2,3,1]),
    ("head_quantum",[2,3,1]), ("boundary_title",[2]), ("boundary_unit",[2]),
])
async def test_same_plu_changed_variant_or_native_units_restarts_through_normal_api(
        tmp_path, monkeypatch, fault, expected_pages):
    initial = await seed_category(tmp_path)
    before = raw_category(tmp_path)
    head = initial["state"]["perekrestok_category"]["head"]
    proof = head["variant_rows"]
    assert [entry["identity"][0] for entry in proof] == head["sku_rows"]
    assert proof[0] == {"identity":["7000001","творог тестовый 5% 180 г",180.0,"g"],
                        "source_units":{"unitName":"шт","quantum":1000}}
    assert initial["state"]["category_boundary_variants"][0]["identity"][0] == "7000049"
    workers = install_reader(monkeypatch,fault)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api,initial)
        assert result["status"] == "index_restarted" and result["reason"] == "category_page_changed"
        assert result["pages_read"] == 0 and only_category(engine.catalog_queue)["state"]["next_offset"] == 0
        assert raw_category(tmp_path) == before
        assert workers[0].feed_pages == expected_pages
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_replayed_head_price_or_stock_change_does_not_change_variant_proof(tmp_path,monkeypatch):
    initial = await seed_category(tmp_path)
    original_head = deepcopy(initial["state"]["perekrestok_category"]["head"])
    workers = install_reader(monkeypatch,"head_price_stock")
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api,initial)
        assert result["status"] == "continued" and workers[0].feed_pages == [2,3,1]
        head = only_category(engine.catalog_queue)["state"]["perekrestok_category"]["head"]
        assert head["generation"] == original_head["generation"]
        assert head["variant_rows"] == original_head["variant_rows"]
        assert raw_category(tmp_path)["sku_prices"]["7000001"]["price_rub"] == 49.99
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_legacy_sku_only_report_is_not_upgraded_to_variant_proof_on_terminal_replay(tmp_path,monkeypatch):
    report = await catalog.read_category_products(CategoryReader(),"410",117,max_pages=2)
    for page in report["pages"]:
        page.pop("variant_rows")
    old = report["category_head"]
    report["category_head"] = catalog.category_head("410","2017",117,old["sku_rows"],old["observed_at"])
    import_category_pass(tmp_path,report,"410")
    initial = only_category(CatalogQueue(tmp_path))
    assert "category_boundary_variants" not in initial["state"]
    assert "variant_rows" not in initial["state"]["perekrestok_category"]["head"]
    workers = install_reader(monkeypatch,"head_package")
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await continue_category(api,initial)
        assert result["status"] == "continued" and workers[0].feed_pages == [2,3,1]
        head = only_category(engine.catalog_queue)["state"]["perekrestok_category"]["head"]
        assert head["generation"] == report["category_head"]["generation"] and head["rechecked_at"]
        assert "variant_rows" not in head
    finally:
        await engine.transport.close()


def test_weighted_variant_anchor_retains_native_unit_and_step_without_price_or_stock():
    from tests.test_perekrestok_native import BANANAS

    row = deepcopy(BANANAS)
    anchor, = catalog.category_variant_rows([row])
    assert anchor["identity"][2:] == [0,"kg"]
    assert anchor["source_units"]["unit"] == 2 and anchor["source_units"]["quantumStep"] == 500
    changed = deepcopy(row)
    changed.update(priceTag={"price":1},balanceState="none")
    assert catalog.same_category_variants([anchor],catalog.category_variant_rows([changed]))
    changed["masterData"]["quantumStep"] = 750
    assert not catalog.same_category_variants([anchor],catalog.category_variant_rows([changed]))
    assert set(anchor) == {"identity","source_units"}


@pytest.mark.asyncio
async def test_tampered_ordered_head_variant_is_rejected_before_reader_requests():
    report = await catalog.read_category_products(CategoryReader(),"410",117,max_pages=2)
    report["category_head"]["variant_rows"][0]["identity"][1] = "творог другой 5% 180 г"
    reader = CategoryReader()
    with pytest.raises(ValueError,match="category_head_unverified"):
        await catalog.read_category_products(reader,"410",117,max_pages=1,previous=report)
    assert reader.calls == [] and reader.feed_pages == []
