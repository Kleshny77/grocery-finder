import asyncio

import pytest

from grocery import shopping_api
from grocery.dixy import Dixy
from grocery.engine import Engine
from grocery.models import SearchRequest, SourceResult, Store
from tests.test_magnolia_category import category_api


@pytest.mark.asyncio
@pytest.mark.parametrize("with_expected", [True, False], ids=["explicit-version", "selected-cursor-version"])
async def test_dixy_continuation_rejects_replaced_generation_at_same_offset(tmp_path, monkeypatch, with_expected):
    engine = Engine(tmp_path)
    request = SearchRequest(query="творог", sources=["dixy"])
    store = Store(id="1604", name="Дикси", address="Москва, Контрольная улица, д. 2",
                  latitude=55.75, longitude=37.6)
    state = {"source": "dixy", "store": store.model_dump(), "sales_channel": "dixy_http_store",
             "scope": "network_index_then_store_article_prices", "query": request.query,
             "offset": 0, "next_offset": 2, "limit": 10, "total_index_hits": 5,
             "product_ids": ["100", "101"], "unresolved_product_ids": ["100"]}
    original = engine.catalog_queue.record(request, state)
    entering_more = asyncio.Event()
    reads = []
    more = shopping_api.more

    async def signal_before_lock(*args, **kwargs):
        entering_more.set()
        return await more(*args, **kwargs)

    async def read_catalog(reader, _request):
        reads.append(reader.continuation_state)
        return SourceResult(source="dixy", status="partial")

    monkeypatch.setattr(shopping_api, "more", signal_before_lock)
    monkeypatch.setattr(Dixy, "search", read_catalog)
    payload = {"queue_id": original["id"], "max_pages": 1}
    if with_expected:
        payload["expected_last_attempt"] = original["last_attempt"]
    try:
        async with category_api(engine) as api:
            async with engine.search_lock:
                submitted = (await api.post("/api/catalog-queue/continue", json=payload)).raise_for_status().json()
                await asyncio.wait_for(entering_more.wait(), timeout=2)
                replacement = engine.catalog_queue.record(request, {
                    **state, "product_ids": ["200", "201"], "unresolved_product_ids": ["200"],
                }, advance=True, restart_index=True)
                assert replacement["id"] == original["id"]
                assert replacement["last_attempt"] != original["last_attempt"]
                assert replacement["state"]["next_offset"] == original["state"]["next_offset"] == 2
                batches = engine.catalog_queue.batches()
            result = (await api.get(f"/api/catalog-queue/jobs/{submitted['job_id']}")).raise_for_status().json()
        assert result["status"] == "cursor_already_advanced"
        assert result["request_budget"]["used"] == 0
        assert not reads
        assert engine.catalog_queue.batches() == batches
        current = engine.catalog_queue.get(original["id"])
        assert current["seen_ids"] == ["200", "201"]
        assert current["last_attempt"] == replacement["last_attempt"]
        assert current["state"]["next_offset"] == 2
    finally:
        await engine.transport.close()
