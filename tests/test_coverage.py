from uuid import UUID
from datetime import datetime, timedelta, timezone

import pytest

from grocery import engine as engine_module
from grocery.engine import Engine
from grocery.models import Offer, SearchRequest, SourceResult, Store


def test_source_status_age_grows_after_the_search_without_rewriting_the_saved_check():
    captured = datetime.now(timezone.utc) - timedelta(seconds=10)
    saved = {"status": "partial", "read_method": "api", "data_age_seconds": 7,
             "checked_at": captured.isoformat(), "observed_at": captured.isoformat(),
             "offer_count": 1, "matched_offer_count": 1, "candidate_offer_count": 1}
    entry = engine_module.source_entry(registry_item("source"), saved, provider_present=True)
    assert 17 <= entry["data_age_seconds"] < 19
    assert saved["data_age_seconds"] == 7
    assert entry["observed_at"] == saved["observed_at"]


def test_old_source_status_does_not_pretend_stock_is_still_current():
    captured = (datetime.now(timezone.utc) - timedelta(seconds=700)).isoformat()
    check = {"status": "ok", "read_method": "api", "data_age_seconds": 0,
             "checked_at": captured, "observed_at": captured,
             "confirmed_nearby_offer_count": 1, "confirmed_delivery_offer_count": 0}
    entry = engine_module.source_entry(registry_item("source"), check, provider_present=True)
    assert entry["readiness"] == "stale"
    assert entry["data_stale"] is True
    assert entry["home_offers_verified"] is False
    assert entry["confirmed_nearby_offer_count"] == 1  # The historical count is retained.
    assert entry["observed_at"] == captured


def registry_item(source, **extra):
    return {"id": source, "name": source, "implemented": True, "catalog_implemented": True,
            "access_mode": "api", **extra}


def local_offer(source, id="curd", price=90, **extra):
    return Offer(id=id, source=source, name="Творог 200 г", price_rub=price,
                 store=Store(id="store", name=source, address="Москва, Амурская, 2", distance_m=500),
                 fulfillment="pickup", store_context_verified=True, availability="confirmed", **extra)


class Fixed:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def search(self, request):
        self.calls += 1
        return self.result.model_copy(deep=True)


def make_engine(tmp_path, monkeypatch, registry, results):
    monkeypatch.setattr(engine_module, "SOURCE_CATALOG", registry)
    engine = Engine(tmp_path)
    engine.providers = {source: Fixed(result) for source, result in results.items()}
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize("guard_status", ["network_blocked", "ok"])
async def test_access_guard_never_becomes_working_catalog_or_winner(tmp_path, monkeypatch, guard_status):
    registry = [registry_item("guard", catalog_implemented=False, access_mode="access_guard"), registry_item("scoped")]
    results = {"guard": SourceResult(source="guard", status=guard_status, offers=[local_offer("guard", price=1)]),
               "scoped": SourceResult(source="scoped", status="ok", offers=[local_offer("scoped", price=90)])}
    engine = make_engine(tmp_path, monkeypatch, registry, results)
    try:
        response = await engine.search(SearchRequest(query="творог"))
        entries = {source["source"]: source for source in response["sources"]}
        assert entries["guard"]["independent_catalog_source"] is False
        assert entries["guard"]["catalog_received"] is False
        assert entries["guard"]["confirmed_nearby_offer_count"] is None
        assert "каталог не подключён" in entries["guard"]["readiness_label"]
        assert entries["scoped"]["nearby_catalog_offer_count"] == 1
        assert entries["scoped"]["confirmed_nearby_offer_count"] == 0
        assert entries["scoped"]["confirmed_delivery_offer_count"] == 0
        assert response["winners"]["price"]["kg"]["source"] == "scoped"
        assert response["coverage_summary"]["catalog_nearby_source_count"] == 1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_catalog_candidates_and_wrong_building_do_not_count_as_home_confirmed(tmp_path, monkeypatch):
    catalog = local_offer("catalog")
    catalog.fulfillment, catalog.store = "catalog", None
    wrong_home = local_offer("catalog", id="wrong")
    wrong_home.fulfillment = "delivery"
    wrong_home.delivery_address_verified = True
    wrong_home.delivery_verified_address = "Москва, Амурская улица, 1А корпус 2"
    delivered = local_offer("delivery")
    delivered.fulfillment = "delivery"
    delivered.store.distance_m = 5000
    delivered.delivery_address_verified = True
    delivered.delivery_verified_address = SearchRequest(query="творог").location.address
    registry = [registry_item("catalog"), registry_item("delivery"), registry_item("unqueried")]
    engine = make_engine(tmp_path, monkeypatch, registry, {
        "catalog": SourceResult(source="catalog", status="partial", offers=[catalog, wrong_home]),
        "delivery": SourceResult(source="delivery", status="ok", offers=[delivered])})
    try:
        response = await engine.search(SearchRequest(query="творог", catalog_only=False))
        entries = {source["source"]: source for source in response["sources"]}
        assert set(entries) == {"catalog", "delivery", "unqueried"}
        assert entries["catalog"]["readiness"] == "catalog_only"
        assert entries["catalog"]["confirmed_nearby_offer_count"] == 0
        assert entries["catalog"]["confirmed_delivery_offer_count"] == 0
        assert entries["catalog"]["candidate_offer_count"] == 2
        assert entries["delivery"]["confirmed_delivery_offer_count"] == 1
        assert entries["unqueried"]["matched_offer_count"] is None
        assert not entries["unqueried"]["checked_in_search"]
        assert response["coverage_summary"]["confirmed_delivery_source_count"] == 1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_closed_and_redirected_networks_stay_listed_without_duplicate_price_sources(tmp_path, monkeypatch):
    registry = [registry_item("lenta"), registry_item("okey", alias_of="lenta", access_mode="redirect", catalog_implemented=False),
                registry_item("closed", service_closed=True, access_mode="closed", catalog_implemented=False)]
    engine = make_engine(tmp_path, monkeypatch, registry, {
        "lenta": SourceResult(source="lenta", status="ok", offers=[local_offer("lenta")]),
        "okey": SourceResult(source="okey", status="ok", offers=[local_offer("okey", price=1)]),
        "closed": SourceResult(source="closed", status="ok", offers=[local_offer("closed", price=1)])})
    try:
        response = await engine.search(SearchRequest(query="творог", sources=["okey", "lenta", "closed"]))
        entries = {source["source"]: source for source in response["sources"]}
        assert engine.providers["lenta"].calls == 1
        assert engine.providers["okey"].calls == 0
        assert engine.providers["closed"].calls == 0
        assert entries["okey"]["readiness"] == "redirected"
        assert entries["closed"]["readiness"] == "closed"
        assert response["coverage_summary"]["listed_network_count"] == 3
        assert response["coverage_summary"]["independent_catalog_source_count"] == 1
        assert response["matched_offers"] == 1
        assert response["winners"]["price"]["kg"]["source"] == "lenta"
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_successful_access_check_is_not_a_catalog_even_if_browser_assist_exists(tmp_path, monkeypatch):
    registry = [registry_item("browser", access_mode="browser", browser_assist=True, browser_url="https://store.example/")]
    engine = make_engine(tmp_path, monkeypatch, registry, {
        "browser": SourceResult(source="browser", status="ok", read_method="access_check")})
    try:
        response = await engine.search(SearchRequest(query="творог"))
        source = response["sources"][0]
        assert source["readiness"] == "access_only"
        assert source["confirmed_delivery_offer_count"] is None
        assert not source["catalog_received"]
        assert not source["home_offers_verified"]
        assert not response["browser_tasks"] and not response["background_web_tasks"]
        assert response["interactive_browser_enabled"] is False
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_coverage_uses_query_relevance_and_filters_instead_of_raw_offer_count(tmp_path, monkeypatch):
    not_matching = local_offer("scoped", id="dessert")
    not_matching.name = "Сырок творожный 40 г"
    no_stock = local_offer("scoped", id="empty", stock=0)
    engine = make_engine(tmp_path, monkeypatch, [registry_item("scoped")], {
        "scoped": SourceResult(source="scoped", status="ok", offers=[local_offer("scoped"), not_matching, no_stock])})
    try:
        response = await engine.search(SearchRequest(query="творог"))
        source = response["sources"][0]
        assert source["offer_count"] == 3
        assert source["matched_offer_count"] == 1
        assert source["nearby_catalog_offer_count"] == 1
        assert source["confirmed_nearby_offer_count"] == 0
        last = engine.sources()[0]
        assert last["checked_query"] == "творог"
        assert last["nearby_catalog_offer_count"] == 1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_browser_supplement_reranks_full_original_candidates_without_refetching(tmp_path, monkeypatch):
    clock = datetime.now(timezone.utc)
    old_time = (clock-timedelta(minutes=1)).isoformat()
    new_time = clock.isoformat()
    registry = [registry_item("browser", access_mode="browser", browser_assist=True), registry_item("other")]
    engine = make_engine(tmp_path, monkeypatch, registry, {
        "browser": SourceResult(source="browser", status="ok", observed_at=old_time,
                                offers=[local_offer("browser", price=10, observed_at=old_time)]),
        "other": SourceResult(source="other", status="ok", observed_at=old_time,
                              offers=[local_offer("other", id="hidden_cheap", price=20, observed_at=old_time),
                                      local_offer("other", id="hidden_second", price=30, observed_at=old_time)])})
    try:
        original = await engine.search(SearchRequest(query="творог", limit=1))
        search_id = original["search_id"]
        UUID(hex=search_id)
        assert len(original["groups"]["nearby_catalog"]) == 1
        assert original["groups"]["nearby_catalog"][0]["source"] == "browser"
        request_copy = engine.get_search_request(search_id)
        request_copy.query = "молоко"
        assert engine.get_search_request(search_id).query == "творог"
        validated = SourceResult(source="browser", status="ok", read_method="agent_browser", observed_at=new_time,
                                 browser_evidence={"url": "https://store.example/catalog", "query": "творог"},
                                 offers=[local_offer("browser", id="new", price=40, observed_at=new_time)])
        updated = await engine.replace_browser_source(search_id, validated)
        assert updated["search_id"] == search_id
        assert updated["matched_offers"] == 3  # Replacement, not an appended duplicate.
        assert updated["winners"]["price"]["kg"]["id"] == "hidden_cheap"
        assert updated["winners"]["price"]["kg"]["observed_at"] == old_time
        sources = {source["source"]: source for source in updated["sources"]}
        assert sources["other"]["observed_at"] == old_time
        assert sources["browser"]["observed_at"] == new_time
        assert sources["browser"]["browser_evidence"] == validated.browser_evidence
        assert sources["browser"]["nearby_catalog_offer_count"] == 1
        assert sources["other"]["nearby_catalog_offer_count"] == 2
        assert engine.providers["browser"].calls == engine.providers["other"].calls == 1
        assert updated["freshness"]["browser_supplement_applied"]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_missing_or_expired_snapshot_rejects_supplement(tmp_path, monkeypatch):
    engine = make_engine(tmp_path, monkeypatch, [registry_item("browser")], {
        "browser": SourceResult(source="browser", status="ok", offers=[local_offer("browser")])})
    clock = [100.0]
    engine.snapshot_clock = lambda: clock[0]
    validated = SourceResult(source="browser", status="ok", read_method="agent_browser", offers=[local_offer("browser")])
    try:
        with pytest.raises(ValueError, match="не найден"):
            await engine.replace_browser_source("missing", validated)
        response = await engine.search(SearchRequest(query="творог"))
        clock[0] += 301
        with pytest.raises(ValueError, match="старше пяти минут"):
            await engine.replace_browser_source(response["search_id"], validated)
        assert not engine.search_snapshots
        assert engine.providers["browser"].calls == 1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_recent_search_snapshot_count_is_bounded(tmp_path, monkeypatch):
    engine = make_engine(tmp_path, monkeypatch, [registry_item("scoped")], {
        "scoped": SourceResult(source="scoped", status="ok", offers=[local_offer("scoped")])})
    engine.snapshot_capacity = 2
    try:
        first = await engine.search(SearchRequest(query="творог"))
        await engine.search(SearchRequest(query="творог"))
        last = await engine.search(SearchRequest(query="творог"))
        assert len(engine.search_snapshots) == 2
        with pytest.raises(ValueError):
            engine.get_search_request(first["search_id"])
        assert engine.get_search_request(last["search_id"]).query == "творог"
    finally:
        await engine.transport.close()
