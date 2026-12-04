from types import SimpleNamespace
import time

import httpx
import pytest

from grocery.background_x5 import BackgroundX5
from grocery.catalog_queue import CatalogQueue
from grocery.eda import MultiCatalog
from grocery.engine import Engine
from grocery.models import SearchRequest, SourceResult, Offer, Store, now
from grocery.x5 import x5_access_failure


class Channel:
    def __init__(self, result):
        self.result, self.requests = result, []

    async def search(self, req):
        self.requests.append(req)
        return self.result


@pytest.mark.asyncio
async def test_nearby_direct_success_is_not_overwritten_by_unmapped_edadeal():
    branch = dict(store_id="33BA", address="Москва, Амурская 1А к1", distance_m=131)
    store = Store(id="33BA", name="Пятёрочка", address=branch["address"], distance_m=131)
    direct = Channel(SourceResult(source="pyaterochka", status="ok",
        offers=[Offer(id="123", source="pyaterochka", name="Кола 1 л", price_rub=99,
                      store=store, store_context_verified=True, fulfillment="pickup")],
        browser_evidence={"transport": "headless_camoufox_api", "branches": [{**branch, "state": "offers"}]}))
    promos = Channel(SourceResult(source="pyaterochka", status="partial",
        browser_evidence={"branches": [{**branch, "state": "unmapped"}]}))
    delivery = Channel(None)
    result = await MultiCatalog("pyaterochka", direct, delivery, promos).search(
        SearchRequest(query="кола", pyaterochka_store="nearby"))
    assert len(result.browser_evidence["branches"]) == 1
    assert result.browser_evidence["branches"][0]["state"] == "offers"
    assert result.browser_evidence["direct_transport"] == "headless_camoufox_api"
    assert direct.requests[0].pyaterochka_store is None
    assert not delivery.requests


@pytest.mark.asyncio
async def test_no_matches_is_distinct_from_unmapped():
    branch = dict(store_id="D184", address="Москва, Никитинская 22А стр1", distance_m=934)
    direct = Channel(SourceResult(source="pyaterochka", status="ok",
        browser_evidence={"branches": [{**branch, "state": "no_matches"}]}))
    promos = Channel(SourceResult(source="pyaterochka", status="partial",
        browser_evidence={"branches": [{**branch, "state": "unmapped"}]}))
    result = await MultiCatalog("pyaterochka", direct, Channel(None), promos).search(
        SearchRequest(query="кола", pyaterochka_store="nearby"))
    assert result.browser_evidence["branches"][0]["state"] == "no_matches"


@pytest.mark.asyncio
async def test_x5_worker_preserves_retry_after_without_exposing_other_headers(tmp_path, monkeypatch):
    class WorkerInput:
        def write(self, payload):
            pass

        async def drain(self):
            pass

    async def receive():
        return {"status": 503, "retry_after": "600", "data": None}

    reader = BackgroundX5(SimpleNamespace(runtime=tmp_path))
    reader.process = SimpleNamespace(stdin=WorkerInput())
    monkeypatch.setattr(reader, "receive", receive)
    before = time.time()
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await reader.get("https://5d.5ka.ru/api/catalog/v2/stores/TEST/products/123", mode="store")
    response = raised.value.response
    assert response.status_code == 503 and dict(response.headers) == {"retry-after": "600"}
    failure = x5_access_failure(raised.value, "detail")
    assert failure["code"] == "rate_limited" and failure["http_status"] == 503
    assert before + 600 <= failure["retry_after"] <= time.time() + 600


@pytest.mark.asyncio
async def test_x5_source_pause_stops_fresh_search_and_selected_read(tmp_path):
    queue = CatalogQueue(tmp_path)
    retry_after = time.time() + 600
    queue.pause_source("pyaterochka", retry_after)

    async def untouched(*args, **kwargs):
        pytest.fail("No network calls before the source pause expires")

    reader = BackgroundX5(SimpleNamespace(runtime=tmp_path, json=untouched))
    request = SearchRequest(query="кола", pyaterochka_store="T001")
    for result in (await reader.search(request), await reader.operation(request, untouched)):
        assert result.error_code == "backoff" and not result.offers
        assert result.browser_evidence["retry_after"] == retry_after


@pytest.mark.asyncio
async def test_multicatalog_keeps_detail_failure_with_confirmed_listing_prices():
    store = Store(id="T001", name="Пятёрочка", address="Тестовая улица, 1", distance_m=15)
    offer = Offer(id="123", source="pyaterochka", name="Кола 1 л", price_rub=99,
                  store=store, store_context_verified=True, fulfillment="pickup")
    failure = {"stage": "detail", "code": "rate_limited", "http_status": 429}
    page = {"source": "pyaterochka", "stop_reason": "rate_limited", "read_failure": failure}
    direct = Channel(SourceResult(source="pyaterochka", status="partial", offers=[offer], stores=[store],
        truncated=True, error_code="rate_limited",
        browser_evidence={"failure_scope": "source", "read_failure": failure, "pagination": [page]}))
    promos = Channel(SourceResult(source="pyaterochka", status="partial"))
    result = await MultiCatalog("pyaterochka", direct, None, promos).search(SearchRequest(query="кола"))
    assert result.offers == [offer] and result.error_code == "rate_limited"
    assert result.browser_evidence["read_failure"] == failure and result.truncated


@pytest.mark.asyncio
async def test_multicatalog_saves_addressed_x5_index_without_offers(tmp_path):
    engine = Engine(tmp_path)
    request = SearchRequest(query="творог", pyaterochka_store="T001")
    store = Store(id="T001", name="Пятёрочка", address="Тестовая улица, 1", distance_m=15,
                  latitude=request.location.latitude, longitude=request.location.longitude)
    sku = "100001"
    page = {"source":"pyaterochka", "store":store.model_dump(), "query":"творог",
            "offset":0, "next_offset":None, "limit":10,
            "product_ids":[sku], "processed_product_ids":[sku], "x5_detail_anchors":{
                sku:{"sku":sku, "name":"Творог 100 г", "amount":100.0,"amount_unit":"g",
                     "store_id":store.id,"listed_at":now(),
                     "listing_url":"https://5d.5ka.ru/api/catalog/v3/stores/T001/search"}
            }}
    direct = Channel(SourceResult(source="pyaterochka", status="partial", read_method="native_browser",
                                  stores=[store], browser_evidence={"pagination":[page]}))
    try:
        result = await MultiCatalog("pyaterochka", direct, None, None).search(request)
        assert not result.offers and result.read_method == "native_browser"
        engine._save_snapshot(request,[result])
        summary, = engine.catalog_queue.x5_detail_progress(include_records=True)
        assert (summary["index_skus"],summary["usable_anchors"],summary["pending"]) == (1,1,1)
        assert summary["records"][0]["detail_observed_at"] is None
    finally:
        await engine.transport.close()
