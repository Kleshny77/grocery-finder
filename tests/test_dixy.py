from urllib.parse import parse_qs

import httpx
import pytest
from tests.retail_requests import retail_search_request

from grocery.dixy import Dixy
from grocery.ranking import access_group


def point(id, address, lat=55.8084, lon=37.7601):
    return {"id": id, "geometry": {"coordinates": [lat, lon]},
            "properties": {"balloonContentBody": address, "balloonContentHeader": "ДИКСИ " + id}}


def product(address, **changes):
    return {"id": "p", "title": "Творог 5% 200 г", "weight": "240 гр", "symbol": "шт",
            "amount": 9, "quantity": 0, "priceSimple": "124.99", "oldPriceSimple": "149.99",
            "canBuy": True, "store": {"storeAddress": address}, "url": "/product/tvorog/", **changes}


def connect(monkeypatch, handler, *, map_rows=()):
    # Legacy fixtures exercise the explicit suggestions fallback.
    async def unavailable_index(*args, **kwargs):
        raise ValueError('Index unavailable')
    monkeypatch.setattr(Dixy, '_index', unavailable_index)
    def transport(request):
        if request.url.path == '/ajax/stores-json.php':
            return httpx.Response(200, json=list(map_rows))
        return handler(request)

    monkeypatch.setattr(Dixy, "_client", lambda _: httpx.AsyncClient(
        base_url="https://dixy.ru", transport=httpx.MockTransport(transport)))
    return Dixy(None)


@pytest.mark.asyncio
async def test_every_nearby_store_has_isolated_context_and_readback(monkeypatch):
    addresses = {"1": "Москва, улица Тестовая, д. 1", "2": "Москва, улица Тестовая, д. 2"}
    selected, seen = [], []
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(200, text="Dixy")
        if request.method == "POST":
            body = parse_qs(request.content.decode())
            if body["action"] == ["getSelfPoints"]:
                return httpx.Response(200, json=[point(id, address) for id, address in addresses.items()])
            assert body["action"] == ["saveStore"]
            assert "cookie" not in request.headers  # A new session for each selected store.
            id = body["store_id"][0]
            selected.append(id)
            return httpx.Response(200, text="\n \n", headers={"Set-Cookie": f"test_store={id}; Path=/"})
        id = request.headers["cookie"].split("=")[1]
        seen.append((id, request.url.params["searchQuery"]))
        return httpx.Response(200, json={"products": [product(addresses[id])]})
    provider = connect(monkeypatch, handler)
    result = await provider.search(retail_search_request(query="творог"))
    assert sorted(selected) == ["1", "2"] and sorted(id for id, _ in seen) == ["1", "2"]
    assert len(result.offers) == 2 and all(o.store_context_verified for o in result.offers)
    assert all(access_group(o, retail_search_request(query="творог")) == "nearby_catalog" for o in result.offers)
    assert all(access_group(o, retail_search_request(query="творог", catalog_only=False)) == "nearby_unconfirmed" for o in result.offers)
    assert result.status == "partial" and result.truncated and "4 товаров" in result.message
    offer = result.offers[0]
    assert offer.amount == 200 and offer.unit_price == 624.95
    assert offer.stock is None and offer.nutrition.fiber is None
    assert offer.metrics['catalog_read']['website_buyable'] is True
    assert offer.evidence_urls and any("weight" in w for w in offer.warnings)


@pytest.mark.asyncio
async def test_wrong_store_and_nonboolean_can_buy_cannot_confirm_stock(monkeypatch):
    address = "Москва, Тестовая, 1"
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(200)
        if request.method == "POST":
            body = parse_qs(request.content.decode())
            return httpx.Response(200, json=[point("1", address)]) if body["action"] == ["getSelfPoints"] else httpx.Response(200, text=" ")
        return httpx.Response(200, json={"products": [
            product("Москва, Тестовая, 99"), product(address, id="string", canBuy="true"),
            product(address, id="out", canBuy=False, section_id='11', section='Творог'),
            product(address, id="dessert", title="Сырок творожный 40 г")
        ]})
    result = await connect(monkeypatch, handler).search(retail_search_request(query="творог"))
    assert len(result.offers) == 3
    assert not result.offers[0].store_context_verified and result.offers[0].availability == "unknown"
    assert result.offers[1].availability == "unknown"
    assert result.offers[2].availability == "unknown"
    assert result.offers[2].metrics['catalog_read'] == {
        'website_buyable':False, 'category_id':'11', 'category_name':'Творог', 'category_scope':'addressed_product_card'}
    assert not result.offers[0].metrics and not result.offers[1].metrics
    assert all(o.stock is None for o in result.offers)


@pytest.mark.asyncio
async def test_locator_alias_outside_radius_cannot_prove_dixy_branch_price(monkeypatch):
    address = 'Москва, Тестовая, д. 1'
    def handler(request):
        if request.url.path == '/':
            return httpx.Response(200)
        assert parse_qs(request.content.decode())['action'] == ['getSelfPoints']
        return httpx.Response(200, json=[point('1', address)])
    result = await connect(monkeypatch, handler, map_rows=[point('2','Москва, ул. Тестовая, 1',lat=55.85)]).search(
        retail_search_request(query='творог'))
    assert not result.offers and [s.id for s in result.stores] == ['1']
    assert result.error_code == 'store_context_unverified'
    assert result.browser_evidence['branches'][0]['state'] == 'context_mismatch'


@pytest.mark.asyncio
async def test_official_map_branch_is_checked_before_using_delivery_candidate(monkeypatch):
    address = 'Москва, Тестовая, д. 1'
    def handler(request):
        if request.url.path == '/':
            return httpx.Response(200)
        if request.method == 'POST':
            values = parse_qs(request.content.decode())
            if values['action'] == ['getSelfPoints']:
                return httpx.Response(200, json=[])
            assert values['action'] == ['saveStore'] and values['store_id'] == ['1']
            assert values['isDelivery'] == ['false']
            return httpx.Response(200)
        return httpx.Response(200, json={'products':[product(address)]})

    req = retail_search_request(query='творог')
    result = await connect(monkeypatch, handler, map_rows=[point('1', address)]).search(req)
    offer, = result.offers
    assert offer.store.id == '1' and offer.store_context_verified
    assert offer.metrics['catalog_read']['directory'] == 'official_store_map'
    assert offer.availability == 'unknown'
    assert access_group(offer, req) == 'nearby_catalog'
    assert result.browser_evidence['store_map_status'] == 'read'


@pytest.mark.asyncio
async def test_each_search_is_live_and_loyalty_price_is_explicit(monkeypatch):
    address, queries = "Москва, Тестовая, 1", []
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(200)
        if request.method == "POST":
            body = parse_qs(request.content.decode())
            return httpx.Response(200, json=[point("1", address)]) if body["action"] == ["getSelfPoints"] else httpx.Response(200, text=" ")
        queries.append(request.url.params["searchQuery"])
        return httpx.Response(200, json={"products": [product(address, priceSimple=str(50 + len(queries)), badges=[{"title": "-20% по карте"}])]})
    provider = connect(monkeypatch, handler)
    first = await provider.search(retail_search_request(query="творог"))
    second = await provider.search(retail_search_request(query="творог"))
    assert queries == ["творог", "творог"]
    assert first.offers[0].price_rub == 51 and second.offers[0].price_rub == 52
    assert second.offers[0].requires_loyalty and not second.offers[0].cache_hit


@pytest.mark.asyncio
async def test_nearest_delivery_store_does_not_verify_recipient_address(monkeypatch):
    address = "Москва, Дальняя, 1"
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(200)
        if request.method == "POST":
            body = parse_qs(request.content.decode())
            if body["action"] == ["getSelfPoints"]:
                return httpx.Response(200, json=[point("1", address, lat=55.9)])
            if body["action"] == ["getNearestStore"]:
                return httpx.Response(200, json={"ID": "1", "ADDRESS": address})
            assert body["address"] == [retail_search_request(query="творог").location.address]
            return httpx.Response(200, text=" ")
        return httpx.Response(200, json={"products": [product(address)]})
    result = await connect(monkeypatch, handler).search(retail_search_request(query="творог"))
    offer = result.offers[0]
    assert offer.store_context_verified
    assert offer.fulfillment == "delivery_candidate" and not offer.delivery_address_verified
    assert access_group(offer, retail_search_request(query="творог")) == "catalog_only"
    assert access_group(offer, retail_search_request(query="творог", catalog_only=False)) == "delivery_unconfirmed"
    assert offer.delivery_fee_rub is None and offer.minimum_order_rub is None


@pytest.mark.asyncio
async def test_unverified_weighted_price_is_skipped(monkeypatch):
    address = "Москва, Тестовая, 1"
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(200)
        if request.method == "POST":
            body = parse_qs(request.content.decode())
            return httpx.Response(200, json=[point("1", address)]) if body["action"] == ["getSelfPoints"] else httpx.Response(200, text=" ")
        return httpx.Response(200, json={"products": [product(address, title="Бананы весовые", symbol="кг")]})
    result = await connect(monkeypatch, handler).search(retail_search_request(query="бананы"))
    assert result.offers == [] and "Весовые" in result.message and result.truncated
