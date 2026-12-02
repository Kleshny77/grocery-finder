import pytest

from grocery.engine import Engine
from grocery.models import Offer, SearchRequest, SourceResult


@pytest.mark.asyncio
async def test_one_failed_store_does_not_hide_working_store(tmp_path):
    e = Engine(tmp_path)
    class Good:
        async def search(self, req):
            return SourceResult(source="lenta", status="partial", offers=[Offer(id="x", source="lenta", name="Творог 200 г", price_rub=60)])
    class Bad:
        async def search(self, req):
            raise RuntimeError("secret-cookie-value must never be exposed")
    e.providers = {"lenta": Good(), "magnit": Bad()}
    try:
        r = await e.search(SearchRequest(query="творог"))
        assert r["matched_offers"] == 1
        assert next(x for x in r["sources"] if x["source"] == "magnit")["status"] == "error"
        assert "secret-cookie" not in str(r)
    finally:
        await e.transport.close()


@pytest.mark.asyncio
async def test_unknown_source_is_not_silently_ignored(tmp_path):
    e = Engine(tmp_path)
    try:
        with pytest.raises(ValueError):
            await e.search(SearchRequest(query="творог", sources=["imaginary-store"]))
    finally:
        await e.transport.close()


@pytest.mark.asyncio
async def test_live_is_default_and_bypasses_raw_and_snapshot_caches(tmp_path):
    e = Engine(tmp_path)
    class Changing:
        calls = 0
        async def search(self, req):
            self.calls += 1
            # Simulate provider use of the raw response cache, including cached
            # details which otherwise could get a misleading new observed_at.
            price = e.transport.cache.setdefault("price", 50 + self.calls)
            return SourceResult(source="magnit", status="ok", offers=[Offer(id="x", source="magnit", name="Творог 200 г", price_rub=price)])
    changing = Changing()
    e.providers = {"magnit": changing}
    try:
        first = await e.search(SearchRequest(query="творог"))
        second = await e.search(SearchRequest(query="творог"))
        assert changing.calls == 2
        assert first["groups"]["catalog_only"][0]["price_rub"] == 51
        assert second["groups"]["catalog_only"][0]["price_rub"] == 52
        assert second["freshness"]["requested"] == "live"
        assert second["freshness"]["cached_sources"] == []
        assert not second["sources"][0]["cache_hit"]
    finally:
        await e.transport.close()


@pytest.mark.asyncio
async def test_explicit_cache_preserves_original_retrieval_time(tmp_path):
    e = Engine(tmp_path)
    observed = "2026-01-01T00:00:00+00:00"
    class Snapshot:
        calls = 0
        async def search(self, req):
            self.calls += 1
            return SourceResult(source="magnit", status="ok", observed_at=observed,
                                offers=[Offer(id="x", source="magnit", name="Творог 200 г", price_rub=50, observed_at=observed)])
    snapshot = Snapshot()
    e.providers = {"magnit": snapshot}
    try:
        await e.search(SearchRequest(query="творог"))
        cached = await e.search(SearchRequest(query="творог", refresh=False))
        assert snapshot.calls == 1
        assert cached["sources"][0]["cache_hit"]
        assert cached["sources"][0]["observed_at"] == observed
        assert cached["sources"][0]["data_age_seconds"] > 0
        assert cached["groups"]["catalog_only"][0]["observed_at"] == observed
        assert cached["groups"]["catalog_only"][0]["cache_hit"]
        assert cached["freshness"]["cached_sources"] == ["magnit"]
    finally:
        await e.transport.close()
