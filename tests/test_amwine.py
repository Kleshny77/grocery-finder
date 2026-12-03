import json

import httpx
import pytest

from grocery.amwine import Amwine
from grocery.budget import Budget, BudgetClient, current_budget
from grocery.models import SearchRequest


@pytest.mark.asyncio
async def test_stale_card_and_budget_do_not_discard_verified_other_sku(monkeypatch):
    req = SearchRequest(query="шоколад")
    shop = {"XML_ID":"904", "ID":"9", "NAME":"Москва, Тестовая улица, 4", "ACTIVE":"Y",
            "LAT":req.location.latitude, "LON":req.location.longitude}
    selected = '<script id="app-address-picker-data">' + json.dumps({"currentShop":shop}) + '</script>'

    def respond(request):
        path = request.url.path
        if path.endswith('/ajax_call.php'):
            return httpx.Response(200, text=f"window.Adinadin.shops = {json.dumps([shop])};\n")
        if path.endswith('/remember.php'):
            return httpx.Response(200, text='')
        if path == '/':
            return httpx.Response(200, text=selected + '{"diginetica":{"apiKey":"test"}}')
        if path == '/autocomplete':
            return httpx.Response(200, json={"products":[{"id":i, "link_url":f"/catalog/shokolad-{i}/",
                "attributes":{"article":[f"{i:04d}"]}} for i in range(1,4)]})
        if path == '/catalog/shokolad-1/':
            return httpx.Response(404)
        assert path == '/catalog/shokolad-2/'
        card = json.dumps({"@type":"Product", "sku":"0002", "name":"Шоколад 100 г",
                           "offers":{"price":109,"priceCurrency":"RUB"}})
        return httpx.Response(200, text=selected + f'<script type="application/ld+json">{card}</script>')

    monkeypatch.setattr("grocery.amwine.BudgetClient",
                        lambda **options: BudgetClient(transport=httpx.MockTransport(respond), **options))
    token = current_budget.set(Budget(6))
    try:
        result = await Amwine(None).search(req)
    finally:
        current_budget.reset(token)
    offer, = result.offers
    assert offer.price_rub == 109 and offer.store.id == "904" and offer.store_context_verified
    assert offer.metrics["catalog_read"]["retailer_article"] == "0002"
    assert result.error_code == "request_budget"
    branch, = result.browser_evidence["branches"]
    assert branch["state"] == "offers" and branch["stale_cards"] == 1
