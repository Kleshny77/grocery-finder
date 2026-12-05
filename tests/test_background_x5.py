import pytest

from grocery.eda import MultiCatalog
from grocery.models import SearchRequest, SourceResult, Offer, Store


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
@pytest.mark.parametrize("status,error_code", [("ok", None), ("network_blocked", "http_forbidden")])
async def test_branch_price_only_leaves_empty_or_denied_native_result_intact(status, error_code):
    native = SourceResult(source="pyaterochka", status=status, error_code=error_code,
        browser_evidence={"branches": [{"store_id": "ABCD",
            "state": "no_matches" if status == "ok" else "unavailable"}]})
    direct, delivery, publisher = Channel(native), Channel(None), Channel(None)
    request = SearchRequest(query="кола", sources=["pyaterochka"], pyaterochka_store="nearby",
                            branch_price_only=True)
    result = await MultiCatalog("pyaterochka", direct, delivery, publisher).search(request)
    assert result is native
    assert len(direct.requests) == 1 and direct.requests[0].pyaterochka_store is None
    assert not publisher.requests and not delivery.requests


@pytest.mark.asyncio
async def test_direct_and_mixed_branch_queries_keep_separate_cache_entries(tmp_path):
    from grocery.engine import Engine

    store = Store(id="123", name="Дикси", address="Тестовая улица, 1", latitude=55.8, longitude=37.6)
    offer = Offer(id="1010", source="dixy", name="Творог 200 г", price_rub=90, store=store,
                  store_context_verified=True, fulfillment="pickup", sales_channel="dixy_web_store")
    direct = Channel(SourceResult(source="dixy", status="ok", offers=[offer]))
    promo = offer.model_copy(update={"id": "promo-1010", "sales_channel": "edadeal"})
    publisher = Channel(SourceResult(source="dixy", status="partial", offers=[promo]))
    engine = Engine(tmp_path)
    engine.providers["dixy"] = MultiCatalog("dixy", direct, None, publisher)
    regular = SearchRequest(query="творог", sources=["dixy"], refresh=False)
    scoped = regular.model_copy(update={"branch_price_only": True})
    try:
        mixed = await engine.run_source("dixy", regular)
        native = await engine.run_source("dixy", scoped)
        native_cached = await engine.run_source("dixy", scoped)
        mixed_cached = await engine.run_source("dixy", regular)
    finally:
        await engine.transport.close()

    assert "branch_price_only" not in regular.model_dump()
    assert scoped.model_dump()["branch_price_only"] is True
    assert [request.branch_price_only for request in direct.requests] == [False, True]
    assert publisher.requests == [regular]
    assert {offer.sales_channel for offer in mixed.offers} == {"dixy_web_store", "edadeal"}
    assert {offer.sales_channel for offer in native.offers} == {"dixy_web_store"}
    assert not mixed.cache_hit and not native.cache_hit
    assert native_cached.cache_hit and mixed_cached.cache_hit
    assert {offer.sales_channel for offer in native_cached.offers} == {"dixy_web_store"}
    assert {offer.sales_channel for offer in mixed_cached.offers} == {"dixy_web_store", "edadeal"}


@pytest.mark.asyncio
async def test_branch_price_job_retains_direct_price_after_restart(tmp_path):
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs

    store = Store(id='123', name='Дикси', address='Тестовая улица, 1', latitude=55.8, longitude=37.6)
    offer = Offer(id='1010', source='dixy', name='Творог 200 г', price_rub=90, store=store,
                  store_context_verified=True, fulfillment='pickup', sales_channel='dixy_web_store')
    promo = offer.model_copy(update={'id': 'promo-1010', 'sales_channel': 'edadeal'})
    direct = Channel(SourceResult(source='dixy', status='ok', offers=[offer, promo]))
    request = SearchRequest(query='творог', sources=['dixy'], dixy_store_id='123', branch_price_only=True,
                            location={'address': store.address, 'latitude': store.latitude,
                                      'longitude': store.longitude, 'radius_m': 100})
    engine = Engine(tmp_path)
    engine.providers['dixy'] = direct
    storage = tmp_path / 'branch-jobs.sqlite3'
    jobs = SearchJobs(engine.search, storage_path=storage, resume_model=SearchRequest)
    key = 'branch-restart-test-1010'
    try:
        started = await jobs.start(request, wait_seconds=0, attempt_key=key)
        completed = await jobs.poll(started['job_id'])
        assert 'branch_price_observations' in completed, completed
        assert [row['id'] for row in completed['branch_price_observations']] == ['1010']
        engine.search_snapshots.clear()
        with pytest.raises(ValueError):
            engine.get_search_catalog_prices(completed['search_id'])
        recovered_jobs = SearchJobs(engine.search, storage_path=storage, resume_model=SearchRequest)
        try:
            recovered = await recovered_jobs.start(request, attempt_key=key)
            assert recovered['branch_price_observations'] == completed['branch_price_observations']
        finally:
            await recovered_jobs.close()
        assert direct.requests == [request]
    finally:
        await jobs.close()
        await engine.transport.close()
