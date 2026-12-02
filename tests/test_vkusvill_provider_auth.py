import json
from types import SimpleNamespace

import httpx
import pytest

from grocery import providers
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
                           "weight": {"value": 200, "unit": "г"}}], "meta": {"has_more": False}}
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
