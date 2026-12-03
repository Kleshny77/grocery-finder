import json

import httpx
import pytest

from grocery.budget import Budget, BudgetClient, current_budget
from grocery.fixprice import FixPriceNative, product_nutrition
from grocery.models import SearchRequest
from grocery.ranking import rank


class NativeFixPrice:
    def __init__(self):
        self.calls = []
        self.zero = False
        self.closed = False
        self.near = False
        self.issue_key = True
        self.food = True
        self.city = "Москва"
        self.card_correct = False
        self.truncated = False

    def client(self):
        def handle(request):
            self.calls.append((request.method, request.url.path))
            path = request.url.path.removeprefix("/buyer/v1")
            if path == "/location/city/3":
                return httpx.Response(200, json={"id": 3, "title": self.city, "latitude": 55.755819, "longitude": 37.617644})
            if path == "/store":
                assert request.url.params["cityId"] == "3"
                req = SearchRequest(query="вода")
                return httpx.Response(200, json=[{"id": 736, "pfm": "2658", "address": "Москва, Окружной проезд, 2А",
                    "latitude": req.location.latitude + (0 if self.near else .031), "longitude": req.location.longitude,
                    "cityId": 3, "isActive": True, "temporarilyClosed": self.closed, "warehouse": False},
                    {"id": 999, "address": "Другой город", "latitude": req.location.latitude, "longitude": req.location.longitude,
                     "cityId": 10, "isActive": True}])
            if path == "/auth/check":
                return httpx.Response(200, json={}, headers={"X-Key": "disposable-private-session"} if self.issue_key else {})
            if path == "/store/736":
                point = SearchRequest(query="вода").location
                return httpx.Response(200, json={"id": 736, "pfm": "2658" if self.card_correct else "another-store",
                    "address": "Москва, Окружной проезд, 2А", "latitude": point.latitude,
                    "longitude": point.longitude, "isActive": True, "temporarilyClosed": False})
            if path == "/product/1":
                return httpx.Response(200, json={"id": 1, "title": "Вода питьевая 0,5 л", "extraDescriptions": [
                    {"alias": "nutritionalValue", "value": "На 100 г: белки 0 г, жиры 0 г, углеводы 0 г. 0 ккал."}],
                    "variants":[
                        {"id":11,"properties":[{"alias":"fake","value":"Ассортимент"}],"price":"29.50","count":20},
                        {"id":12,"properties":[{"alias":"variant","value":"Негазированная"}],
                         "price":"29.50","count":4,"barcode":"4601234567893"}]})
            if path == "/product/search":
                if self.near and self.card_correct:
                    assert request.headers["x-pfm"] == "2658"
                    assert request.headers["x-delivery-type"] == "store:2658"
                else:
                    assert "x-pfm" not in request.headers
                assert request.headers["X-Key"] == "disposable-private-session"
                assert request.url.params["autocomplete"] == "0"
                assert request.url.params["sort"] == "min"
                assert json.loads(request.content)["searchText"] == "вода"
                return httpx.Response(200, headers={"x-count": "12" if self.truncated else "1"}, json={"zeroQueries": self.zero, "products": [
                    {"id": 1, "title": "Вода питьевая 0,5 л", "price": "29.50", "specialPrice": "10.00",
                     "url": ("produkty-i-napitki/" if self.food else "bytovaya-himiya/") + "p-1-voda",
                     "inStock": 100, "active": True, "forbidden": False}]})
            raise AssertionError(path)
        return BudgetClient(transport=httpx.MockTransport(handle))


@pytest.mark.asyncio
async def test_keyword_search_replaces_full_category_scan_and_keeps_region_stock_unverified():
    native = NativeFixPrice()
    result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    assert len(result.offers) == 1
    offer = result.offers[0]
    assert offer.price_rub == 29.5 and offer.unit_price == 59
    assert offer.availability == "unknown" and offer.stock is None
    assert not offer.store_context_verified and offer.store is None and not offer.delivery_address_verified
    assert rank(result.offers, SearchRequest(query="вода"))["winners"]["price"] == {}
    assert len(native.calls) == 5 and not any("category" in path for _, path in native.calls)
    assert "точек нет" in result.message and len(result.stores) == 1
    assert "disposable-private-session" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_map_marker_at_home_does_not_verify_product_store_or_delivery():
    native = NativeFixPrice()
    native.near = True
    result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    assert result.stores[0].distance_m == 0
    assert result.status == "error" and not result.offers
    assert rank(result.offers, SearchRequest(query="вода"))["winners"]["price"] == {}


@pytest.mark.asyncio
async def test_branch_catalog_uses_verified_card_and_native_selection_headers():
    native = NativeFixPrice()
    native.near = native.card_correct = True
    req = SearchRequest(query="вода")
    result = await FixPriceNative(native.client).search(req)
    assert len(result.offers) == 1
    offer = result.offers[0]
    assert offer.store_context_verified and offer.store.id == "736"
    assert offer.availability == "unknown" and offer.stock is None
    assert offer.nutrition.basis == "unknown" and offer.amount_unit == "ml"
    assert offer.nutrition.fiber is None
    assert rank(result.offers, req)["winners"]["price"]["liter"].price_rub == 29.5
    assert result.browser_evidence["checked_store_ids"] == ["736"]
    variants = offer.metrics["catalog_read"]["variants"]
    assert len(variants) == 1 and variants[0]["id"] == "12"
    assert variants[0]["labels"] == ["Негазированная"] and variants[0]["catalog_quantity"] == 4
    assert variants[0]["published_price_rub"] == 29.5 and offer.stock is None


def test_structured_per_ml_nutrients_do_not_inherit_calories_per_gram():
    label = product_nutrition({"extraDescriptions":[
        {"alias":"nutritionalValue","value":"На 100 г: 55 ккал."},
        {"alias":"nutritionalValueSeparated","value":{"description":"На 100 мл", "protein":2}},
    ]})
    assert label.basis == "100ml" and label.protein == 2 and label.kcal is None


def test_partial_structured_nutrients_keep_missing_values_from_same_basis_text():
    label = product_nutrition({"extraDescriptions": [
        {"alias": "nutritionalValue", "value": "На 100 г: белки 2 г, жиры 0 г, углеводы 3 г. 20 ккал."},
        {"alias": "nutritionalValueSeparated", "value": {"description": "На 100 г", "protein": "2"}},
    ]})
    assert (label.basis, label.kcal, label.protein, label.fat, label.carbs) == ("100g", 20, 2, 0, 3)
    assert label.fiber is None and "20 ккал" in label.evidence


@pytest.mark.parametrize("structured", [
    {"description": "На 100 г", "protein": 5},
    {"description": "На 100 г", "protein": -2},
    {"description": "На порцию", "protein": 2},
])
def test_structured_nutrient_conflict_negative_or_unknown_basis_blocks_text_merge(structured):
    label = product_nutrition({"extraDescriptions": [
        {"alias": "nutritionalValue", "value": "На 100 г: белки 2 г, жиры 0 г, углеводы 3 г. 20 ккал."},
        {"alias": "nutritionalValueSeparated", "value": structured},
    ]})
    assert label.kcal is label.fat is label.carbs is label.fiber is None
    assert label.protein == (structured["protein"] if structured["protein"] >= 0 else None)


def test_structured_energy_has_no_assumed_kcal_unit_or_unknown_basis_merge():
    label = product_nutrition({"extraDescriptions": [
        {"alias": "nutritionalValue", "value": "Белки 2 г, жиры 1 г. 20 ккал."},
        {"alias": "nutritionalValueSeparated", "value": {"description": "На порцию", "energyValue": 84}},
    ]})
    assert label.basis == "unknown" and label.kcal is label.protein is label.fat is None
    structured_only = product_nutrition({"extraDescriptions": [
        {"alias": "nutritionalValueSeparated", "value": {"description": "На 100 г", "energyValue": 84, "protein": 2}},
    ]})
    assert structured_only.kcal is None and structured_only.protein == 2


@pytest.mark.asyncio
async def test_request_limit_in_optional_details_preserves_branch_prices():
    native = NativeFixPrice()
    native.near = native.card_correct = native.truncated = True
    token = current_budget.set(Budget(5))
    try:
        result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    finally:
        current_budget.reset(token)
    assert result.error_code == "request_budget" and result.truncated
    assert len(result.offers) == 1 and result.offers[0].price_rub == 29.5
    branch = result.browser_evidence["branches"][0]
    assert branch["state"] == "offers" and branch["detail_stop_reason"] == "request_budget"
    assert branch["search_total"] == 12 and branch["search_rows"] == 1 and not branch["search_complete"]


@pytest.mark.asyncio
async def test_native_zero_query_recommendations_are_not_treated_as_matches():
    native = NativeFixPrice()
    native.zero = True
    result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    assert result.offers == []


@pytest.mark.asyncio
async def test_non_food_search_matches_are_excluded():
    native = NativeFixPrice()
    native.food = False
    result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    assert result.offers == []


@pytest.mark.asyncio
async def test_closed_and_other_city_stores_are_not_nearby_points():
    native = NativeFixPrice()
    native.closed = native.near = True
    result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    assert result.stores == [] and "не подтвердил" in result.message


@pytest.mark.asyncio
async def test_missing_anonymous_session_stops_without_fabricating_key_or_price():
    native = NativeFixPrice()
    native.issue_key = False
    result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    assert result.status == "network_blocked" and result.read_method == "access_check"
    assert result.offers == []
    assert not any(path.endswith("/product/search") for _, path in native.calls)


@pytest.mark.asyncio
async def test_moscow_region_readback_is_required():
    native = NativeFixPrice()
    native.city = "Омск"
    result = await FixPriceNative(native.client).search(SearchRequest(query="вода"))
    assert result.status == "unsupported_region" and result.offers == []
    assert len(native.calls) == 1


@pytest.mark.asyncio
async def test_all_branches_are_read_beyond_old_six_store_cap():
    point=SearchRequest(query='вода').location
    rows=[{'id':i,'pfm':str(i),'address':f'Москва, Дом {i}', 'latitude':point.latitude,'longitude':point.longitude,
           'cityId':3,'isActive':True} for i in range(1,12)]
    def respond(request):
        if request.url.path.endswith('/location/city/3'):
            return httpx.Response(200,json={'id':3,'title':'Москва','latitude':55.755819,'longitude':37.617644})
        if request.url.path.endswith('/store'):return httpx.Response(200,json=rows)
        raise AssertionError(request.url)
    class Reader(FixPriceNative):
        async def _shop_catalog(self,store,pfm,req):
            return [], {"search_complete":True, "search_pages":1, "stop_reason":"end"}
    result=await Reader(lambda:httpx.AsyncClient(transport=httpx.MockTransport(respond))).search(SearchRequest(query='вода'))
    assert len(result.browser_evidence['checked_store_ids'])==11
    assert len(result.browser_evidence['branches'])==11 and not result.truncated
