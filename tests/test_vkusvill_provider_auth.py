import json
from types import SimpleNamespace

import httpx
import pytest

from grocery import providers
from grocery.discounts import distinct_offers
from grocery.models import SearchRequest, Store
from grocery.transport import NeedsLogin
from grocery.vkusvill_auth import VkusvillAuthError


@pytest.mark.asyncio
async def test_personal_catalog_uses_local_token_without_guessing_a_physical_store(tmp_path, monkeypatch):
    private = tmp_path / "vkusvill-oauth"
    private.mkdir()
    (private / "tokens.json").write_text("{}")
    requests = []
    class LocalAuth:
        def __init__(self, runtime):
            assert runtime == private
        async def access_token(self):
            return "LOCAL-TEST-SECRET"
    monkeypatch.setattr(providers, "VkusvillAuth", LocalAuth)

    async def handle(request):
        assert request.headers["mcp-protocol-version"] == "2025-11-25"
        tool = json.loads(request.content)["params"]["name"]
        requests.append((tool, request.headers.get("authorization")))
        data = {"items": [{"id": "1", "name": "Творог 200 г", "price": {"current": 99},
                           "weight": {"value": 200, "unit": "г"}, "category": [{"id": 50393, "name": "Творог"}]}],
                "meta": {"has_more": False},
                "facets": {"categories": [{"category_id": 45, "category_name": "Творог"}]}}
        return httpx.Response(200, json={"result": {"structuredContent": {"ok": True, "data": data}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider = providers.Vkusvill(SimpleNamespace(runtime=tmp_path, http=http, cache={}))
        async def nearby(request):
            return [Store(id="220677", name="ВкусВилл", address=request.location.address, distance_m=0)]
        provider.local_stores = nearby
        result = await provider.search(SearchRequest(query="творог", per_source_limit=10))
        assert result.offers[0].fulfillment == "delivery_candidate"
        assert result.offers[0].store is None
        assert result.offers[0].delivery_address_verified is False
        assert result.offers[0].metrics["catalog_read"]["category_path"][0]["id"] == "50393"
        assert result.browser_evidence["search_window"]["category_filters"] == [{"id": 45, "name": "Творог"}]
        assert "LOCAL-TEST-SECRET" not in result.model_dump_json()
        await provider.call("vkusvill_shops", {"page": 1})
        assert requests == [("vkusvill_products_search", "Bearer LOCAL-TEST-SECRET"), ("vkusvill_shops", None)]


@pytest.mark.asyncio
async def test_expired_personal_session_has_a_sanitized_error(tmp_path, monkeypatch):
    private = tmp_path / "vkusvill-oauth"
    private.mkdir()
    (private / "tokens.json").write_text("{}")
    class Expired:
        def __init__(self, runtime): pass
        async def access_token(self):
            raise VkusvillAuthError("PRIVATE-TEST-DETAIL")
    monkeypatch.setattr(providers, "VkusvillAuth", Expired)
    provider = providers.Vkusvill(SimpleNamespace(runtime=tmp_path))
    with pytest.raises(NeedsLogin) as error:
        await provider.call("vkusvill_products_search", {"q": "творог"})
    assert "PRIVATE-TEST-DETAIL" not in str(error.value)


def test_vkusvill_preserves_native_sku_amount_categories_and_label():
    raw = {"id": 1001, "name": 'Салат «Оливье»', "unit": "шт", "price": {"current": 159, "currency": "RUB"},
           "weight": {"value": .15, "unit": "кг"}, "category": [{"id": 21, "name": "Салаты"}],
           "properties": [{"name": "Состав", "value": "картофель<br>морковь"},
               {"name": "Пищевая ценность в 100 г", "value": "Белки 4 г; жиры 10 г; углеводы 7 г; 134 ккал"},
               {"name": "Пищевая ценность в 100 мл", "value": "Белки 1 г; 20 ккал"},
               {"name": "Клетчатка", "value": "Клетчатка 2 г"}]}
    first = providers.Vkusvill.parse(raw)
    larger = providers.Vkusvill.parse({**raw, "id": 1002, "weight": {"value": .3, "unit": "кг"}})
    weighted = providers.Vkusvill.parse({"id": 731, "name": "Бананы", "unit": "кг",
                                        "price": {"current": 172}, "weight": None})
    assert first.catalog_product_id == "1001" and first.amount == 150
    assert first.ingredients == "картофель морковь" and first.ingredients_observed_at == first.observed_at
    assert first.nutrition.basis == "100g" and first.nutrition.protein == 4 and first.nutrition.fiber is None
    assert first.metrics["catalog_read"]["category_path"] == [{"id": "21", "name": "Салаты"}]
    assert distinct_offers([first, larger], 10)[1] == 2
    assert larger.amount == 300 and larger.price_basis == "package"
    assert weighted.price_basis == "kg" and weighted.amount is None and weighted.unit_price == 172
    assert providers.Vkusvill.parse({**raw, "unit": "100 г"}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("returned_sku", [1001, 1002])
async def test_exact_vkusvill_sku_keeps_public_card_when_locator_fails(returned_sku):
    async def handle(request):
        if request.method == "GET":
            return httpx.Response(503)
        params = json.loads(request.content)["params"]
        assert params == {"name": "vkusvill_product_details", "arguments": {"id": 1001}}
        data = {"id": returned_sku, "name": "Салат 150 г", "unit": "шт", "price": {"current": 159}}
        return httpx.Response(200, json={"result": {"structuredContent": {"data": data}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider = providers.Vkusvill(SimpleNamespace(http=http))
        provider.catalog_authenticated = True  # A previous search cannot change this public card's scope.
        result = await provider.search(SearchRequest(query="артикул 1001"))
    if returned_sku == 1001:
        offer, = result.offers
        assert offer.catalog_product_id == "1001"
        assert not offer.store_context_verified and not offer.catalog_context_verified and not result.stores
        assert "справочник магазинов не ответил" in result.message and "Личный" not in result.message
        assert result.browser_evidence["search_window"]["scope"] == "exact_sku"
    else:
        assert result.error_code == "sku_context" and not result.offers
