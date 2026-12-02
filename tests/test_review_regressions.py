from copy import deepcopy

import pytest

from grocery.metro import parse_nutrition as metro_nutrition
from grocery.models import SearchRequest
from grocery.providers import Lenta
from grocery.ranking import rank


class LentaTransport:
    def __init__(self):
        self.calls = []
        self.extra_hubs = []
        self.product = {
            "id": 7, "storeId": 1000, "name": "Творог 200 г",
            "prices": {"price": 9000}, "count": 5, "features": {},
        }

    async def cached_json(self, url, **kwargs):
        req = SearchRequest(query="творог")
        if url.endswith("/nearest/hub"):
            return {"hubs": [{"id": 1000, "aliasId": 100, "shopType": "HM",
                              "address": "Москва, Амурская, 2", "distance": 0}, *self.extra_hubs]}
        assert url.endswith("/v1/stores")
        return {"stores": [{"id": 100, "type": "hypermarket", "address": "Амурская, 2", "cityName": "Москва",
                            "lat": req.location.latitude, "long": req.location.longitude}]}

    async def json(self, url, **kwargs):
        self.calls.append((url, deepcopy(kwargs)))
        assert url.endswith("/catalog/v1/items")
        assert kwargs["params"]["stores"] == "1000"
        assert kwargs["params"]["channel"] == "locc"
        return {"items": [self.product], "total": 1}


@pytest.mark.asyncio
async def test_lenta_wrong_search_store_cannot_become_nearby_offer():
    transport = LentaTransport()
    transport.product["storeId"] = 9999
    result = await Lenta(transport).search(SearchRequest(query="творог"))
    assert result.offers == []
    assert len(transport.calls) == 1
    assert result.browser_evidence["branches"][0]["state"] == "context_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["root", "features"])
async def test_lenta_explicit_sale_block_prevents_recommendation(where):
    transport = LentaTransport()
    target = transport.product if where == "root" else transport.product["features"]
    target["isBlockedForSale"] = True
    result = await Lenta(transport).search(SearchRequest(query="творог"))
    assert result.offers[0].availability == "unavailable"
    assert result.offers[0].stock is None
    assert rank(result.offers, SearchRequest(query="творог"))["winners"]["price"] == {}


@pytest.mark.asyncio
async def test_lenta_pickup_price_and_foreign_hub_at_the_same_point():
    transport = LentaTransport()
    transport.extra_hubs = [
        {"id": 2000, "aliasId": 100, "shopType": "DY", "address": "Другой магазин", "distance": 0},
        {"id": 2001, "aliasId": 101, "shopType": "HM", "address": "Соседняя Лента", "distance": 5},
    ]
    transport.product["count"] = 0
    result = await Lenta(transport).search(SearchRequest(query="творог"))
    assert len(result.offers) == 1
    offer = result.offers[0]
    assert offer.price_rub == 90 and offer.unit_price == 450
    assert offer.stock is None and offer.availability == "unknown"
    assert offer.sales_channel == "lenta_online_pickup"
    assert {store.id for store in result.stores} == {"1000"}


def test_metro_conflicting_explicit_nutrient_bases_are_not_merged_as_100g():
    nutrition = metro_nutrition([
        {"name": "Энергетическая ценность, ккал/100 г", "text": "53"},
        {"name": "Белки на 100 мл, г", "text": "3"},
    ])
    assert nutrition.basis == "unknown"
    assert nutrition.kcal == 53 and nutrition.protein == 3
    assert "разные базы" in nutrition.evidence


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["root", "features"])
async def test_lenta_weight_flag_without_price_denominator_is_excluded(where):
    transport = LentaTransport()
    target = transport.product if where == "root" else transport.product["features"]
    target["isWeight"] = True
    result = await Lenta(transport).search(SearchRequest(query="творог"))
    assert result.offers == []
    assert len(transport.calls) == 1
