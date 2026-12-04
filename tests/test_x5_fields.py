import time

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import BudgetClient, consume
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.shopping_api import install
from grocery.x5 import PyaterochkaScoped
from grocery.x5_fields import exact_detail
from tests.test_product_media import png
from tests.test_x5_detail_progress import NativeDetails, progress, request


PHOTO = "https://catalog-images.x5static.net/test/x5-field.png"


@pytest.mark.parametrize(("payload", "state"), [
    ({}, "read_failed"),
    ({"plu":"123","name":"Творог","uom":"шт"}, "read_failed"),
    ({"plu":"123","name":"Творог 100 г","uom":"шт","store_id":"T002"}, "context_unverified"),
    ({"plu":"123","name":"Творог с изюмом 100 г","uom":"шт"}, "variant_unverified"),
    ({"plu":"123","name":"Творог 100г","uom":"шт"}, "verified"),
])
def test_x5_detail_distinguishes_missing_evidence_from_explicit_conflict(payload, state):
    anchor = {"sku":"123","store_id":"T001","name":"Творог 100 г","amount":100.0,"amount_unit":"g"}
    assert exact_detail(anchor, payload)[0] == state


async def indexed_catalog(runtime):
    engine = Engine(runtime)
    native = NativeDetails()
    engine.transport.x5_json = native.get
    try:
        page = await PyaterochkaScoped(engine.transport).search(request())
        assert len(page.offers) == 12
        engine._save_snapshot(request(), [page])
        engine.price_history.record(request(), page)
        cursor, = engine.catalog_queue.rows()
        return cursor, native
    finally:
        await engine.transport.close()


async def run_field_job(engine, cursor, **overrides):
    app = FastAPI()
    install(app, engine, SearchJobs(engine.search))
    payload = {"queue_id":cursor["id"], "x5_field_generation":cursor["x5_detail_generation"],
               "x5_field_limit":1, "max_requests":5, "budget_seconds":15, **overrides}
    async with httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client:
        response = await client.post("/api/catalog-queue/continue", json=payload)
        response.raise_for_status()
        value = response.json()
        while value.get("status") in ("running", "queued"):
            response = await client.get("/api/catalog-queue/jobs/" + value["job_id"])
            value = response.raise_for_status().json()
        return value


@pytest.mark.asyncio
@pytest.mark.parametrize("photo_blocked", [False, True])
async def test_x5_saved_field_job_only_reads_pending_variant_and_never_reprices(tmp_path, photo_blocked):
    cursor, native = await indexed_catalog(tmp_path)
    pending = native.ids[-1]
    engine = Engine(tmp_path)
    api_calls, photos = [], []

    async def exact(url, *, params):
        consume()
        api_calls.append(url)
        value = await native.get(url, params=params)
        if "/products/" in url:
            assert url.endswith("/products/" + pending)
            value["image_links"] = {"normal":[PHOTO]}
            value["prices"] = {"regular":1}
        return value

    def image(request):
        photos.append(str(request.url))
        if photo_blocked:
            return httpx.Response(429, headers={"Retry-After":"1200"})
        return httpx.Response(200, headers={"Content-Type":"image/png"}, content=png())

    engine.transport.x5_json = exact
    await engine.transport.http.aclose()
    engine.transport.http = BudgetClient(transport=httpx.MockTransport(image))
    try:
        with engine.price_history.connect() as db:
            price_history = db.execute("SELECT * FROM prices ORDER BY identity").fetchall()
        obsolete = await run_field_job(engine, cursor, x5_field_generation="0" * 32)
        assert obsolete["status"] == "catalog_generation_changed" and not api_calls
        result = await run_field_job(engine, cursor)
        assert len(api_calls) == 2 and "/cita/v1/stores/T001" in api_calls[0]
        assert api_calls[1].endswith("/products/" + pending) and photos == [PHOTO]
        assert result["field_audit"] == {"attempted":1, "verified":1}
        status, = (await progress(engine))["x5_details"]
        details = next(item for item in status["records"] if item["sku"] == pending)
        assert status["verified_details"] == 13 and status["index_skus"] == 13
        assert details['detail']['basis_source_url'] == native.card['_published_label_basis']['evidence_url']
        assert not {"price_rub", "stock", "availability"} & details.keys()
        if photo_blocked:
            assert result["status"] == "rate_limited" and result["retry_after"] > time.time() + 1100
            assert result["read_failure"]["stage"] == "photo"
            assert status["full_kbju"] == 13 and status["working_photo"] == 0
            again = await run_field_job(engine, cursor)
            assert again["status"] == "backoff" and len(api_calls) == 2 and photos == [PHOTO]
        else:
            assert result["status"] == "fields_observed" and status["working_photo"] == 1
            assert status["full_kbju"] == 13
        assert engine.catalog_queue.get(cursor["id"]) == cursor
        with engine.price_history.connect() as db:
            assert db.execute("SELECT * FROM prices ORDER BY identity").fetchall() == price_history
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_x5_field_job_refuses_changed_branch_before_requesting_product(tmp_path):
    cursor, native = await indexed_catalog(tmp_path)
    engine = Engine(tmp_path)
    calls = []

    async def moved(url, *, params):
        calls.append(url)
        value = await native.get(url, params=params)
        assert "/cita/v1/stores/" in url
        return {**value, "address":"Москва, Другая улица, 9"}

    engine.transport.x5_json = moved
    try:
        result = await run_field_job(engine, cursor)
        assert result["status"] == "context_unverified" and len(calls) == 1
        assert result["field_audit"] == {"attempted":0,"verified":0}
    finally:
        await engine.transport.close()
