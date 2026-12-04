import asyncio

import pytest

from grocery import continuation
from grocery.dixy import Dixy
from grocery.engine import Engine
from grocery.models import SearchRequest, SourceResult, Store
from tests.test_magnolia_category import category_api


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["retry_prices", "repair_price_evidence"])
async def test_dixy_price_job_rechecks_generation_after_waiting_for_search_lock(tmp_path, monkeypatch, mode):
    engine = Engine(tmp_path)
    request = SearchRequest(query="творог", sources=["dixy"])
    store = Store(id="1604", name="Дикси", address="Москва, Контрольная улица, д. 2",
                  latitude=55.75, longitude=37.6)
    state = {"source": "dixy", "store": store.model_dump(), "sales_channel": "dixy_http_store",
             "scope": "network_index_then_store_article_prices", "query": request.query,
             "offset": 0, "next_offset": None, "limit": 10, "total_index_hits": 2,
             "product_ids": ["100", "101"], "unresolved_product_ids": ["100"]}
    original = engine.catalog_queue.record(request, state)
    entered_retry = asyncio.Event()
    reads = []
    retry_prices = continuation.retry_prices

    async def signal_before_lock(*args, **kwargs):
        entered_retry.set()
        return await retry_prices(*args, **kwargs)

    async def read_prices(*args):
        reads.append(args)
        return SourceResult(source="dixy", status="partial")

    monkeypatch.setattr(continuation, "retry_prices", signal_before_lock)
    monkeypatch.setattr(Dixy, "search", read_prices)
    try:
        async with category_api(engine) as api:
            async with engine.search_lock:
                submitted = (await api.post("/api/catalog-queue/continue", json={
                    "queue_id": original["id"], "expected_last_attempt": original["last_attempt"], mode: True,
                })).raise_for_status().json()
                await asyncio.wait_for(entered_retry.wait(), timeout=2)
                replacement = engine.catalog_queue.record(request, {
                    **state, "product_ids": ["200", "201"], "unresolved_product_ids": ["200"],
                }, advance=True, restart_index=True)
                assert replacement["id"] == original["id"] and replacement["last_attempt"] != original["last_attempt"]
                batches = engine.catalog_queue.batches()
            result = (await api.get(f"/api/catalog-queue/jobs/{submitted['job_id']}")).raise_for_status().json()
        assert result["status"] == "cursor_already_advanced"
        assert reads == []
        assert engine.catalog_queue.batches() == batches
        current = engine.catalog_queue.get(original["id"])
        assert current["seen_ids"] == ["200", "201"]
        assert current["last_attempt"] == replacement["last_attempt"]
        assert "price_retry" not in current and "price_evidence_repair" not in current
    finally:
        await engine.transport.close()
