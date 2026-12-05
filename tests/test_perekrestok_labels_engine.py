"""Engine integration only: the label store and retailer are offline fakes."""
import sys
from types import SimpleNamespace

import pytest

from grocery.engine import Engine
from grocery.models import Nutrition, Offer, SearchRequest, SourceResult, Store


PRICE_STAMP = "2026-12-03T15:22:30+00:00"
STOCK_STAMP = "2026-12-03T15:22:29+00:00"
LABEL_STAMP = "2026-12-03T15:00:00+00:00"


def offer(source="perekrestok", channel="direct", sku="4216657"):
    return Offer(id="410:" + sku, catalog_product_id=sku, source=source, sales_channel=channel,
                 name="Творог 5% Молочный знак, 180г", amount=180, amount_unit="g", price_rub=47.99,
                 store=Store(id="410", name="Перекрёсток", address="Москва, Измайловское шоссе, 71А"),
                 fulfillment="pickup", store_context_verified=True, availability="confirmed",
                 observed_at=PRICE_STAMP, stock_observed_at=STOCK_STAMP,
                 stock_evidence="perekrestok_retail_feed_balance_state")


def offline_engine(tmp_path, result):
    engine = object.__new__(Engine)
    engine.transport = SimpleNamespace(runtime=tmp_path)
    engine.catalog = [{"id": result.source}]
    engine.providers = {result.source: object()}
    engine.pomerado = SimpleNamespace(configured=set())
    engine.results, engine.last_status, engine.locks = {}, {}, {}
    engine.search_snapshots, engine.snapshot_capacity, engine.snapshot_ttl_seconds = {}, 20, 300
    engine.snapshot_clock = lambda: 0
    engine._check_summary = lambda observed, request: {"status": observed.status}
    seen = []
    engine.coverage_journal = SimpleNamespace(record=lambda req, observed: seen.append(observed.model_copy(deep=True)))
    engine.price_history = SimpleNamespace(record=lambda req, observed: None)
    fetches = []
    async def fetch(source, request):
        fetches.append(source)
        return result.model_copy(deep=True)
    engine._fetch_source = fetch
    return engine, fetches, seen


def label_store(monkeypatch, runtime, *, fail=False):
    calls = []
    class Labels:
        protein = 16
        def __init__(self, path):
            assert path == runtime
        def apply_offers(self, offers):
            assert all(row.source == "perekrestok" and row.sales_channel == "direct" for row in offers)
            calls.append([row.catalog_product_id for row in offers])
            if fail:
                # Even a partially mutated failed input must not damage the live result.
                offers[0].price_rub = 1
                raise OSError("private fixture diagnostic")
            return [row.model_copy(update={
                "nutrition": Nutrition(basis="100g", kcal=120, protein=self.protein, fat=5, carbs=3),
                "metrics": row.metrics | {"nutrition_observation": {
                    "scope": "perekrestok_product_label", "observed_at": LABEL_STAMP, "cache_hit": True}},
            }) for row in offers]
    monkeypatch.setitem(sys.modules, "grocery.perekrestok_labels", SimpleNamespace(PerekrestokLabels=Labels))
    return Labels, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ok", "partial"])
async def test_fresh_labels_apply_before_snapshot_and_audit_without_changing_trade_evidence(tmp_path, monkeypatch, status):
    rows = [offer(), offer(channel="edadeal"), offer(source="magnit"), offer(sku="4274201")]
    raw = SourceResult(source="perekrestok", status=status, observed_at=PRICE_STAMP, offers=rows)
    engine, fetches, audit = offline_engine(tmp_path, raw)
    _, calls = label_store(monkeypatch, tmp_path)
    result = await engine.run_source("perekrestok", SearchRequest(query="творог"))
    assert fetches == ["perekrestok"] and calls == [["4216657", "4274201"]]
    assert result.observed_at == PRICE_STAMP
    for index, row in enumerate(result.offers):
        assert row.model_dump(exclude={"nutrition", "metrics"}) == rows[index].model_dump(exclude={"nutrition", "metrics"})
        assert row.nutrition.protein == (16 if index in (0, 3) else None)
    cached = next(iter(engine.results.values()))[1]
    assert cached.offers[0].nutrition.protein is None and audit[0].offers[0].nutrition.protein == 16
    assert audit[0].offers[0].metrics["nutrition_observation"]["observed_at"] == LABEL_STAMP
    snapshot_id = engine._save_snapshot(SearchRequest(query="творог"), [result])
    saved = engine._get_snapshot(snapshot_id).results[0].offers[0]
    assert saved.nutrition.protein == 16 and saved.observed_at == PRICE_STAMP


@pytest.mark.asyncio
async def test_cached_search_reads_labels_again_without_retailer_requests_or_rewriting_cached_prices(tmp_path, monkeypatch):
    engine, fetches, _ = offline_engine(tmp_path, SourceResult(source="perekrestok", status="ok", offers=[offer()]))
    labels, calls = label_store(monkeypatch, tmp_path)
    request = SearchRequest(query="творог")
    await engine.run_source("perekrestok", request)
    labels.protein = 18
    result = await engine.run_source("perekrestok", request.model_copy(update={"refresh": False}))
    assert fetches == ["perekrestok"] and calls == [["4216657"], ["4216657"]]
    assert result.cache_hit and result.offers[0].cache_hit
    assert result.offers[0].nutrition.protein == 18
    assert result.offers[0].observed_at == PRICE_STAMP and result.offers[0].stock_observed_at == STOCK_STAMP
    assert result.offers[0].metrics["nutrition_observation"]["observed_at"] == LABEL_STAMP
    cached = next(iter(engine.results.values()))[1]
    assert not cached.cache_hit and cached.offers[0].nutrition.protein is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source,status,method,channel", [
    ("perekrestok", "network_blocked", "api", "direct"),
    ("perekrestok", "error", "api", "direct"),
    ("perekrestok", "partial", "access_check", "direct"),
    ("perekrestok", "ok", "api", "edadeal"),
    ("magnit", "ok", "api", "direct"),
])
async def test_labels_are_not_read_for_other_sources_channels_or_failed_catalogs(tmp_path, monkeypatch, source, status, method, channel):
    engine, _, _ = offline_engine(tmp_path, SourceResult(source=source, status=status, read_method=method,
                                                        offers=[offer(source=source, channel=channel)]))
    _, calls = label_store(monkeypatch, tmp_path)
    result = await engine.run_source(source, SearchRequest(query="творог"))
    assert not calls and result.offers[0].nutrition.basis == "unknown"


@pytest.mark.asyncio
async def test_local_label_read_failure_preserves_fresh_price_and_stock(tmp_path, monkeypatch):
    original = offer()
    engine, _, _ = offline_engine(tmp_path, SourceResult(source="perekrestok", status="ok", offers=[original]))
    label_store(monkeypatch, tmp_path, fail=True)
    result = await engine.run_source("perekrestok", SearchRequest(query="творог"))
    assert result.status == "ok" and result.offers[0].model_dump() == original.model_dump()
