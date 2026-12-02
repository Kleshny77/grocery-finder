from copy import deepcopy

import httpx
import pytest

from grocery.metro import Metro, parse_nutrition, parse_product
from grocery.models import SearchRequest, Store
from grocery.ranking import rank
from grocery.yarche import Yarche, closure_notice


def response(url, data=None, text=None, status=200):
    return httpx.Response(status, json=data, text=text, request=httpx.Request("GET", url))


def product(**overrides):
    return {"id": 123, "article": 456, "name": "Творог 200 г", "url": "/products/test",
            "packing": {"size": 1, "type": "шт"},
            "attributes": [{"name": "Энергетическая ценность, ккал/100 г", "text": "90"},
                           {"name": "Белки, г", "text": "16"}],
            "stocks": [{"value": 5, "eshop_availability": True,
                        "prices": {"price": 100, "offline": {"price": 90}},
                        "prices_per_unit": {"price": 100, "offline": {"price": 90}}}], **overrides}


class Client:
    def __init__(self, req, near=True):
        self.calls = []
        self.req = req
        self.near = near

    async def get(self, url, **kwargs):
        if url.endswith("/"):
            return response(url, text='API_KEY:"PUBLICAPPKEY"')
        assert "/api/v1/PUBLICAPPKEY/tradecenters" in url
        return response(url, data={"data": [
            {"id": 1, "store_id": 999, "dark_store": True, "address": "Склад",
             "coordinates": {"latitude": self.req.location.latitude, "longitude": self.req.location.longitude}},
            {"id": 99, "store_id": 18, "address": "Москва, магазин METRO",
             "coordinates": {"latitude": self.req.location.latitude + (.001 if self.near else .04),
                             "longitude": self.req.location.longitude}}]})

    async def post(self, url, **kwargs):
        self.calls.append(deepcopy(kwargs))
        return response(url, data={"data": {"search": {"products": {"total": 1, "products": [product()]}}}})


class Transport:
    def __init__(self, req, near=True):
        self.http = Client(req, near)


@pytest.mark.asyncio
async def test_metro_uses_real_store_id_not_directory_row_or_nearby_dark_store():
    request = SearchRequest(query="творог")
    transport = Transport(request)
    result = await Metro(transport).search(request)
    call = transport.http.calls[0]
    assert call["headers"]["x-store-id"] == "18"
    assert call["json"]["variables"]["store"] == 18
    offer = result.offers[0]
    assert offer.price_rub == 90
    assert offer.unit_price == 450
    assert offer.store.id == "18"
    assert offer.store_context_verified
    assert rank(result.offers, request)["preferred_group"] == "nearby_confirmed"


@pytest.mark.asyncio
async def test_far_metro_stock_never_confirms_recipient_delivery():
    request = SearchRequest(query="творог")
    result = await Metro(Transport(request, near=False)).search(request)
    offer = result.offers[0]
    assert offer.price_rub == 100
    assert offer.fulfillment == "delivery_candidate"
    assert not offer.delivery_address_verified
    assert rank(result.offers, request)["preferred_group"] is None


def test_metro_nutrition_requires_explicit_denominator_and_keeps_missing_fiber():
    n = parse_nutrition(product()["attributes"])
    assert n.basis == "100g" and n.kcal == 90 and n.protein == 16 and n.fiber is None
    assert parse_nutrition([{"name": "Белки, г", "text": "16"}]).basis == "unknown"
    assert parse_nutrition([{"name": "Энергетическая ценность, кДж/100 г", "text": "900"}]).kcal is None


def test_metro_zero_stock_and_ambiguous_packs_do_not_win():
    request = SearchRequest(query="творог")
    store = Store(id="18", name="METRO", address="Москва, магазин", distance_m=500)
    p = product()
    p["stocks"][0]["value"] = 0
    offer = parse_product(p, store, request, pickup=True, observed="2026-11-13T12:00:00Z")
    assert rank([offer], request)["matched_offers"] == 0
    assert parse_product(product(packing={"size": 12, "type": "шт"}), store, request,
                         pickup=True, observed="2026-11-13T12:00:00Z") is None
    assert parse_product(product(stocks=[p["stocks"][0], p["stocks"][0]]), store, request,
                         pickup=True, observed="2026-11-13T12:00:00Z") is None


@pytest.mark.asyncio
async def test_yarche_official_closure_is_not_reported_as_no_moscow_delivery():
    text = '<h1>С 1 ноября 2026 интернет-магазин прекратил работу</h1>'
    assert closure_notice(text)
    assert not closure_notice("Сервис временно недоступен")
    class ClosedClient:
        async def get(self, url):
            return response(url, text=text, status=527)
    class ClosedTransport:
        http = ClosedClient()
    result = await Yarche(ClosedTransport()).search(SearchRequest(query="творог"))
    assert result.status == "disabled" and not result.offers
    assert "1 ноября 2026" in result.message
