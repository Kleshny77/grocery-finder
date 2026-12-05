import asyncio
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from grocery.models import SearchRequest
from grocery.providers import Magnit
from grocery.ranking import rank


class MagnitTransport:
    """Current native API shapes with independent search/detail snapshots."""

    def __init__(self, *, local_stores=1, products=1):
        self.local_stores = local_stores
        self.products = products
        self.search_overrides = {}
        self.detail_overrides = {}
        self.search_requests = []
        self.detail_requests = []
        self.active_details = 0
        self.max_active_details = 0
        self.detail_completed = []
        self.store_total = None
        self.store_type = "MM"

    async def json(self, url, **kwargs):
        if "/goods/" in url and "/stores/" in url:
            return await self.read_detail(url, **kwargs)
        body = kwargs["json"]
        if url.endswith("/stores-facade/search/detail"):
            location = SearchRequest(query="творог").location
            stores = [{"externalId": {"storeCode": str(i)}, "address": f"Москва, Амурская, {i}", "storeTypeV2": self.store_type,
                       "coordinates": {"latitude": location.latitude + i * 0.0001, "longitude": location.longitude}}
                      for i in range(1, self.local_stores + 1)]
            # Map can also return stores outside the requested walking radius.
            stores.append({"externalId": {"storeCode": "far"}, "address": "Москва, далеко",
                           "coordinates": {"latitude": location.latitude + 0.05, "longitude": location.longitude}})
            return {"items": stores, "pagination": {"totalCount": self.store_total or len(stores)}}
        assert url.endswith("/goods/search")
        self.search_requests.append(deepcopy(body))
        products = [{"productId": str(i), "name": "Творог 200 г", "price": 10000,
                     "quantity": 5, "storeCode": body["storeCode"], **self.search_overrides}
                    for i in range(1, self.products + 1)]
        return {"items": products, "pagination": {"totalCount": len(products)}}

    async def cached_json(self, url, **kwargs):
        raise AssertionError("Magnit live prices must not use the detail cache")

    async def read_detail(self, url, **kwargs):
        self.detail_requests.append((url, deepcopy(kwargs)))
        self.active_details += 1
        self.max_active_details = max(self.max_active_details, self.active_details)
        try:
            await asyncio.sleep(0)
            product, store = url.split("/goods/", 1)[1].split("/stores/")
            result = {"id": product, "storeCode": store, "price": 12000, "quantity": 3, "seoCode": "tvorog_200g",
                      "isMissing": False, **self.detail_overrides}
            self.detail_completed.append(datetime.now(timezone.utc))
            return result
        finally:
            self.active_details -= 1


@pytest.mark.asyncio
async def test_magnit_requests_actual_store_and_uses_newer_detail_price_and_stock():
    transport = MagnitTransport()
    request = SearchRequest(query="творог")
    result = await Magnit(transport).search(request)
    assert transport.search_requests[0]["storeCode"] == "1"
    assert transport.detail_requests[0][0].endswith("/goods/1/stores/1")
    assert transport.detail_requests[0][1]["params"] == {"storetype": "1", "catalogtype": "1"}
    offer = result.offers[0]
    assert offer.price_rub == 120
    assert offer.unit_price == 600
    assert offer.stock == 3
    assert offer.store_context_verified
    assert offer.sales_channel == "magnit_in_store"
    assert datetime.fromisoformat(offer.observed_at) >= transport.detail_completed[0]
    assert rank(result.offers, request)["winners"]["price"]["kg"].price_rub == 120


@pytest.mark.asyncio
async def test_magnit_search_keeps_price_but_withholds_nutrition_for_varying_manufacturers():
    transport = MagnitTransport()
    transport.detail_overrides.update(details=[
        {'type':'stringType', 'name':'Дополнительная информация',
         'value':'Характеристики могут отличаться — его поставляют разные производители.'},
        {'type':'nutritionFactsType', 'name':'Пищевая ценность на 100 г',
         'parameters':[{'name':'Белки', 'value':'12 г'}]},
    ])
    result = await Magnit(transport).search(SearchRequest(query='творог'))
    offer, = result.offers
    assert offer.price_rub == 120 and offer.stock == 3
    assert offer.metrics['manufacturer_varies'] is True
    assert offer.nutrition.protein is None


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot, override", [
    ("search", {"storeCode": "wrong"}),
    ("detail", {"storeCode": "wrong"}),
    ("detail", {"id": "wrong"}),
])
async def test_magnit_wrong_returned_context_cannot_win(snapshot, override):
    transport = MagnitTransport()
    setattr(transport, f"{snapshot}_overrides", override)
    request = SearchRequest(query="творог", catalog_only=False)
    result = await Magnit(transport).search(request)
    assert not result.offers[0].store_context_verified
    ranked = rank(result.offers, request)
    assert ranked["winners"]["price"] == {}
    assert ranked["group_counts"]["nearby_unconfirmed"] == 1


@pytest.mark.asyncio
async def test_magnit_zero_newer_stock_cannot_win_even_if_is_missing_is_false():
    transport = MagnitTransport()
    transport.detail_overrides = {"quantity": 0, "isMissing": False}
    request = SearchRequest(query="творог")
    result = await Magnit(transport).search(request)
    assert result.offers[0].stock == 0
    assert result.offers[0].availability == "unavailable"
    assert rank(result.offers, request)["winners"]["price"] == {}


@pytest.mark.asyncio
async def test_magnit_checks_all_found_local_stores_with_bounded_parallel_details():
    transport = MagnitTransport(local_stores=3, products=3)
    result = await Magnit(transport).search(SearchRequest(query="творог"))
    assert {body["storeCode"] for body in transport.search_requests} == {"1", "2", "3"}
    assert {store.id for store in result.stores} == {"1", "2", "3"}
    assert len(result.offers) == 9
    assert len(transport.detail_requests) == 9
    assert 1 < transport.max_active_details <= 4


@pytest.mark.asyncio
async def test_magnit_unions_native_cheapest_and_popular_searches_without_duplicate_details():
    class UnionTransport(MagnitTransport):
        async def json(self, url, **kwargs):
            result = await super().json(url, **kwargs)
            if url.endswith("/goods/search"):
                body = kwargs["json"]
                ident = "2" if body["sort"]["type"] == "price" else "3"
                result["items"].append({"productId": ident, "name": "Творог 200 г", "price": 8000,
                                        "quantity": 5, "storeCode": body["storeCode"]})
            return result

        async def read_detail(self, url, **kwargs):
            result = await super().read_detail(url, **kwargs)
            if result["id"] == "2":
                result["price"] = 8000
            return result

    transport = UnionTransport()
    request = SearchRequest(query="творог")
    result = await Magnit(transport).search(request)
    assert [row["sort"] for row in transport.search_requests] == [
        {"order": "asc", "type": "price"}, {"order": "desc", "type": "popularity"}]
    assert {offer.id for offer in result.offers} == {"1", "2", "3"}
    assert len(transport.detail_requests) == 3
    assert rank(result.offers, request)["winners"]["price"]["kg"].id == "2"


@pytest.mark.asyncio
async def test_magnit_labels_truncated_map_instead_of_claiming_complete_coverage():
    transport = MagnitTransport()
    transport.store_total = 101
    result = await Magnit(transport).search(SearchRequest(query="творог"))
    assert result.truncated
    assert result.status == "partial"
    assert "охват всех магазинов не подтверждён" in result.message


@pytest.mark.asyncio
@pytest.mark.parametrize("label,basis,expected", [("1кг", "kg", 12), ("100г", "kg", 120), ("100мл", "liter", 120)])
async def test_weighted_unit_price_uses_its_explicit_label(label, basis, expected):
    transport = MagnitTransport()
    weighted = {"isWeighted": True, "unitPrice": 1200, "unitLabel": label}
    transport.search_overrides = {"weighted": weighted}
    transport.detail_overrides = {"weighted": weighted}
    result = await Magnit(transport).search(SearchRequest(query="творог"))
    assert result.offers[0].price_basis == basis
    assert result.offers[0].unit_price == expected


@pytest.mark.asyncio
async def test_weighted_unknown_price_basis_is_not_guessed_from_product_name():
    transport = MagnitTransport()
    transport.search_overrides = {"weighted": {"isWeighted": True, "unitPrice": 1200, "unitLabel": "?"}}
    result = await Magnit(transport).search(SearchRequest(query="творог"))
    assert result.offers == []


@pytest.mark.asyncio
@pytest.mark.parametrize("store_type,api_type", [("MM", "1"), ("MM_MINI", "13"), ("GM", "2"), ("ME", "6"),
    ("DG", "3"), ("MO", "5"), ("MC", "9"), ("ZARYAD", "16"), ("V1", "8")])
async def test_magnit_catalog_format_is_selected_from_store_not_hardcoded(store_type, api_type):
    transport = MagnitTransport()
    transport.store_type = store_type
    result = await Magnit(transport).search(SearchRequest(query="творог"))
    assert all(r["storeType"] == api_type and r["catalogType"] == "1" for r in transport.search_requests)
    assert transport.detail_requests[0][1]["params"] == {"storetype": api_type, "catalogtype": "1"}
    assert f"shopType={api_type}&catalogType=1" in result.offers[0].url


@pytest.mark.asyncio
async def test_magnit_unknown_format_does_not_fall_back_to_corner_shop():
    transport = MagnitTransport()
    transport.store_type = "NEW_FORMAT"
    result = await Magnit(transport).search(SearchRequest(query="творог"))
    assert not result.offers and not transport.search_requests
    assert result.status == "partial"


@pytest.mark.asyncio
async def test_magnit_matching_product_and_store_in_wrong_mode_cannot_win():
    transport = MagnitTransport()
    transport.detail_overrides = {"pageUrl": "https://magnit.ru/product/1?shopCode=1&shopType=express&catalogType=3"}
    request = SearchRequest(query="творог", catalog_only=True)
    result = await Magnit(transport).search(request)
    assert not result.offers[0].store_context_verified
    assert rank(result.offers, request)["winners"]["price"] == {}


@pytest.mark.asyncio
async def test_unresolved_report_is_excluded_even_after_fresh_api_response(monkeypatch):
    transport = MagnitTransport(products=2)
    transport.search_overrides = {"price": 3999}
    transport.detail_overrides = {"price": 3999}
    monkeypatch.setattr(Magnit, "price_disputes", staticmethod(lambda: {
        ("1", "1"): {"store_id": "1", "product_id": "1", "reported_price_rub": 69.99, "status": "unresolved"}}))
    request = SearchRequest(query="творог", catalog_only=True)
    for _ in range(2):
        result = await Magnit(transport).search(request)
        assert [o.id for o in result.offers] == ["2"]
        assert result.price_conflicts[0]["api_price_rub"] == 39.99
        assert result.price_conflicts[0]["reported_price_rub"] == 69.99
        assert result.price_conflicts[0]["excluded_from_recommendations"]
        assert result.status == "partial"
        assert rank(result.offers, request)["winners"]["price"]["kg"].id == "2"


def test_price_conflict_remains_visible_in_source_coverage():
    from grocery.engine import source_entry
    info = {"id": "magnit", "catalog_implemented": True, "access_mode": "api"}
    report = {"product_id": "1000585767", "reported_price_rub": 69.99, "api_price_rub": 39.99}
    status = source_entry(info, {"status": "partial", "read_method": "api", "price_conflicts": [report]}, provider_present=True)
    assert status["readiness"] == "price_conflict"
    assert status["price_conflicts"] == [report]
