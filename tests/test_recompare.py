import httpx
import pytest
from pydantic import ValidationError

from grocery.engine import Engine
from grocery.models import Offer, QuantityPromotion, RecompareRequest, SearchRequest, SourceResult, Store, now


class Catalog:
    calls = 0

    async def search(self, request):
        self.calls += 1
        self.observed = now()
        shared = dict(source="magnit", name="Шоколад 100г", amount=100, amount_unit="g",
                      observed_at=self.observed, fulfillment="pickup", store_context_verified=True,
                      store=Store(id="1", name="Магнит", address="Москва, Амурская, 2", distance_m=300))
        return SourceResult(source="magnit", status="ok", observed_at=self.observed, offers=[
            Offer(id="bulk", price_rub=100, quantity_promotion=QuantityPromotion(
                price_rub=80, minimum_quantity=2, condition="от 2 шт"), **shared),
            Offer(id="card", price_rub=60, requires_loyalty=True, **shared),
        ])


def winner(result):
    return result["winners"]["price"]["kg"]


@pytest.mark.asyncio
async def test_recompare_retains_raw_offers_prices_and_expiry_without_retailer_calls(tmp_path):
    engine = Engine(tmp_path)
    provider = Catalog()
    engine.providers = {"magnit": provider}
    clock = [1000]
    engine.snapshot_clock = lambda: clock[0]
    try:
        first = await engine.search(SearchRequest(query="шоколад", sources=["magnit"], limit=1))
        assert winner(first)["price_rub"] == 100
        exported = engine.get_search_catalog_prices(first["search_id"])
        assert {o["id"] for o in exported["offers"]} == {"bulk", "card"}
        assert next(o for o in exported["offers"] if o["id"] == "bulk")["price_rub"] == 100
        assert exported["scope"] == "raw_observed_catalog_prices_not_recommendations"
        assert all(o["observed_at"] == provider.observed for o in exported["offers"])
        clock[0] += 30
        bulk = engine.recompare(first["search_id"], RecompareRequest(quantity=2, mode="price"))
        assert winner(bulk)["price_rub"] == 80
        assert bulk["mode"] == "price" and bulk["quantity"] == 2
        assert bulk["freshness"]["snapshot_expires_in_seconds"] == 270
        assert bulk["freshness"]["snapshot_created_at"] == first["freshness"]["snapshot_created_at"]
        assert winner(bulk)["observed_at"] == provider.observed
        assert winner(bulk)["cache_hit"] is True
        assert bulk["freshness"]["requested"] == "recomparison"
        assert bulk["freshness"]["recalculated_without_fetch"] is True
        assert bulk["freshness"]["cached_sources"] == ["magnit"]
        assert engine.get_search_result(bulk["search_id"])["quantity"] == 2
        assert winner(engine.get_search_result(first["search_id"]))["price_rub"] == 100
        assert engine.get_search_request(first["search_id"]).refresh is True
        # The loyalty offer was absent from the original limited display, but
        # remains in the raw snapshot and can now participate.
        card = engine.recompare(bulk["search_id"], RecompareRequest(allow_loyalty=True))
        assert winner(card)["id"] == "card"
        single = engine.recompare(card["search_id"], RecompareRequest(quantity=1, allow_loyalty=False))
        assert winner(single)["price_rub"] == 100
        assert winner(single)["applied_min_quantity"] is None
        assert engine.latest_search_result()["search_id"] == single["search_id"]
        assert provider.calls == 1
        # Deriving multiple results must not renew the original five minutes.
        clock[0] += 270
        with pytest.raises(ValueError, match="старше пяти минут"):
            engine.recompare(single["search_id"], RecompareRequest(quantity=2))
        with pytest.raises(ValueError, match="старше пяти минут"):
            engine.get_search_catalog_prices(first["search_id"])
        assert provider.calls == 1
    finally:
        await engine.transport.close()


@pytest.mark.parametrize("changes", [
    {"query": "сыр"}, {"sources": ["lenta"]}, {"location": {"radius_m": 4000}},
    {"refresh": True}, {"pyaterochka_store": "37PB"}, {"verified_only": False},
    {"catalog_only": False}, {"quantity": 0}, {"quantity": 101}, {"mode": "random"},
])
def test_recompare_cannot_change_catalog_scope_or_invalid_preferences(changes):
    with pytest.raises(ValidationError):
        RecompareRequest.model_validate(changes)


@pytest.mark.asyncio
async def test_recompare_http_route_and_missing_snapshot_never_start_a_search(tmp_path, monkeypatch):
    from grocery import server

    engine = Engine(tmp_path)
    provider = Catalog()
    engine.providers = {"magnit": provider}
    monkeypatch.setattr(server, "engine", engine)
    try:
        first = await engine.search(SearchRequest(query="шоколад", sources=["magnit"]))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver") as client:
            url = "/api/search/" + first["search_id"] + "/recompare"
            result = await client.post(url, json={"quantity": 2})
            assert result.status_code == 200
            assert winner(result.json())["price_rub"] == 80
            assert (await client.post(url, json={"query": "сыр"})).status_code == 422
            assert (await client.post(url, json={"quantity": 0})).status_code == 422
            assert (await client.post("/api/search/missing/recompare", json={"quantity": 2})).status_code == 404
            assert provider.calls == 1
            fresh = await server.recompare_grocery_search(first["search_id"], quantity=2)
            assert fresh["freshness"]["recalculated_without_fetch"] is True
            assert (await server.recompare_grocery_search("missing"))["status"] == "not_found"
            assert (await server.recompare_grocery_search(first["search_id"], quantity=0))["status"] == "rejected"
            assert provider.calls == 1
    finally:
        await engine.transport.close()
