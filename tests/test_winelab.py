from copy import deepcopy

import httpx
import pytest

from grocery.budget import Budget, BudgetClient, current_budget
from grocery.models import SearchRequest
from grocery.ranking import rank
from grocery.winelab import WinelabNative, ordinary_price


def product(stock=3):
    return {"code": "water", "name": "Вода питьевая 1,5 л", "stock": {"stockLevel": stock},
            "price": {"value": 50, "currencyIso": "RUB", "minQuantity": 1, "priceTagColor": "GOLD"},
            "volumePrices": [{"value": 80, "currencyIso": "RUB", "minQuantity": 1, "priceTagColor": "BASE"}]}


class NativeSessions:
    def __init__(self, count=3):
        req = SearchRequest(query="вода")
        self.coords = {f"P{i}": (req.location.latitude + i * .0002, req.location.longitude) for i in range(count)}
        self.sessions = []
        self.stock = 3
        self.after_mismatch = False
        self.before_mismatch = False
        self.after_address_mismatch = False
        self.before_address_mismatch = False
        self.no_selected_address = False
        self.wrong_detail = False
        self.conditional_only = False
        self.disabled = False

    def client(self):
        state = {"pos": None, "searches": 0, "readbacks": 0, "posts": []}
        self.sessions.append(state)

        def handle(request):
            path = request.url.path
            if path == "/store-finder":
                assert request.url.params["q"] == ""
                assert request.url.params["sort"] == "distance-asc"
                rows = [{"name": code, "latitude": lat, "longitude": lon} for code, (lat, lon) in self.coords.items()]
                return httpx.Response(200, json={"data": rows, "pages": 1, "total": len(rows)})
            if path.startswith("/stores/"):
                code = path.split("/")[2]
                lat, lon = self.coords[code]
                return httpx.Response(200, json={"name": "wrong" if self.wrong_detail else code, "active": True,
                                                "geoPoint": {"latitude": lat, "longitude": lon},
                                                "address": {"formattedAddress": f"г. Москва, ул. Амурская, д. {code}, к. 3, 107143"}})
            if path == "/login/popup-form":
                return httpx.Response(200, text='<input value="local-secret-token" name="CSRFToken" type="hidden">')
            if path == "/store-finder/pos":
                from urllib.parse import parse_qs
                form = parse_qs(request.content.decode())
                assert form["CSRFToken"] == ["local-secret-token"]
                state["pos"] = form["storeId"][0]
                state["posts"].append(state["pos"])
                return httpx.Response(200)
            if path == "/view/POSSelectorComponentController/json":
                state["readbacks"] += 1
                code = state["pos"]
                if self.before_mismatch or (self.after_mismatch and state["searches"]):
                    code = "UNRELATED"
                other_building = self.before_address_mismatch or (self.after_address_mismatch and state["searches"])
                building = 2 if other_building else 3
                address = None if self.no_selected_address else f"Москва, Амурская, дом {state['pos']}, корпус {building}"
                return httpx.Response(200, json={"currentPosName": code, "favouritePosName": code,
                                                 "formattedAddress": address})
            if path == "/search/results":
                assert state["pos"] is not None
                state["searches"] += 1
                p = product(self.stock)
                p["disabled"] = self.disabled
                if self.conditional_only:
                    p["volumePrices"] = []
                return httpx.Response(200, json={"results": [p], "pagination": {"numberOfPages": 1}})
            raise AssertionError(path)
        return BudgetClient(transport=httpx.MockTransport(handle))


@pytest.mark.asyncio
async def test_all_nearby_stores_use_independent_native_selection_and_ordinary_price():
    native = NativeSessions(count=6)
    result = await WinelabNative(native.client).search(SearchRequest(query="вода"))
    assert len(result.stores) == len(result.offers) == 6
    sessions = [s for s in native.sessions if s["posts"]]
    assert len(sessions) == 6
    assert {tuple(s["posts"]) for s in sessions} == {(f"P{i}",) for i in range(6)}
    assert all(s["readbacks"] == 2 and s["searches"] == 1 for s in sessions)
    assert all(o.store_context_verified and o.availability == "confirmed" for o in result.offers)
    assert all(o.price_context_method == "winelab_pos_code_and_address_readback" for o in result.offers)
    assert all(o.price_rub == 80 and o.unit_price == 53.33 and not o.requires_loyalty for o in result.offers)
    assert "local-secret-token" not in result.model_dump_json()
    assert rank(result.offers, SearchRequest(query="вода"))["winners"]["price"]["liter"].price_rub == 80


@pytest.mark.asyncio
async def test_tight_budget_finishes_branches_with_post_search_readback():
    native = NativeSessions(count=3)
    budget = Budget(14)
    token = current_budget.set(budget)
    try:
        result = await WinelabNative(native.client).search(SearchRequest(query="вода", per_source_limit=10))
    finally:
        current_budget.reset(token)
    assert result.status == "partial" and result.error_code == "request_budget"
    assert [o.store.id for o in result.offers] == ["P0", "P1"]
    assert [b["state"] for b in result.browser_evidence["branches"]] == ["offers", "offers", "not_checked"]
    assert [state["readbacks"] for state in native.sessions[1:]] == [2, 2]
    assert budget.used == 13


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["after_mismatch", "before_mismatch", "wrong_detail",
                                  "after_address_mismatch", "before_address_mismatch", "no_selected_address"])
async def test_unverified_or_changed_native_store_context_cannot_win(case):
    native = NativeSessions(count=1)
    setattr(native, case, True)
    result = await WinelabNative(native.client).search(SearchRequest(query="вода"))
    assert result.offers == []
    assert result.status == "error" and result.truncated
    if not case.startswith("after_"):
        assert all(s["searches"] == 0 for s in native.sessions)


@pytest.mark.asyncio
async def test_empty_directory_is_not_an_empty_product_catalog():
    native = NativeSessions(count=0)
    result = await WinelabNative(native.client).search(SearchRequest(query="вода"))
    assert not result.stores and not result.offers
    assert result.status == "unsupported_region"
    assert len(native.sessions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stock,disabled,expected", [(0, False, "unavailable"), (None, False, "unknown"), (5, True, "unavailable")])
async def test_search_appearance_without_explicit_stock_never_wins_availability_comparison(stock, disabled, expected):
    native = NativeSessions(count=1)
    native.stock, native.disabled = stock, disabled
    result = await WinelabNative(native.client).search(SearchRequest(query="вода"))
    assert result.offers[0].availability == expected
    assert rank(result.offers, SearchRequest(query="вода", catalog_only=False))["winners"]["price"] == {}
    if expected == "unknown":
        assert rank(result.offers, SearchRequest(query="вода"))["winners"]["price"]["liter"].price_rub == 80


@pytest.mark.asyncio
async def test_card_only_prices_are_not_substituted_for_ordinary_price():
    native = NativeSessions(count=1)
    native.conditional_only = True
    result = await WinelabNative(native.client).search(SearchRequest(query="вода"))
    assert result.offers == []


def test_bulk_and_non_ruble_base_prices_are_not_single_package_prices():
    p = product()
    p["volumePrices"][0]["minQuantity"] = 3
    assert ordinary_price(p) is None
    p["volumePrices"][0]["minQuantity"] = 1
    p["volumePrices"][0]["currencyIso"] = "EUR"
    assert ordinary_price(p) is None


@pytest.mark.asyncio
async def test_native_geographic_pagination_reaches_all_close_stores_before_stopping():
    req = SearchRequest(query="вода")
    calls = []
    def handle(request):
        page = int(request.url.params["page"])
        calls.append(page)
        lat = req.location.latitude
        rows = ([{"name": "near1", "latitude": lat, "longitude": req.location.longitude}] if page == 0 else
                [{"name": "near2", "latitude": lat + .001, "longitude": req.location.longitude},
                 {"name": "far", "latitude": lat + .05, "longitude": req.location.longitude}])
        return httpx.Response(200, json={"data": rows, "pages": 100})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        nearby, truncated = await WinelabNative()._nearby(client, req)
    assert set(nearby) == {"near1", "near2"}
    assert calls == [0, 1] and not truncated
