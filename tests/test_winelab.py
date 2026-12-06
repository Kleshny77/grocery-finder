from copy import deepcopy

import httpx
import pytest
from pydantic import ValidationError

from grocery.budget import Budget, BudgetClient, current_budget
from grocery.jobs import SearchJobs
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
        self.page_products = None
        self.unset_page_metadata = False
        self.photo_requests = []
        self.photo_status = 200

    def client(self):
        state = {"pos": None, "searches": 0, "readbacks": 0, "posts": [], "pages": []}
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
                requested_page = int(request.url.params["page"])
                state["pages"].append(requested_page)
                page = requested_page - 1
                assert page>=0
                if self.page_products is not None:
                    return httpx.Response(200,json={"results":self.page_products[page],"pagination":{
                        "currentPage":-1 if self.unset_page_metadata else page,"pageSize":0,
                        "numberOfPages":len(self.page_products),
                        "totalNumberOfResults":sum(map(len,self.page_products))}})
                p = product(self.stock)
                p["disabled"] = self.disabled
                if self.conditional_only:
                    p["volumePrices"] = []
                return httpx.Response(200, json={"results": [p], "pagination": {"numberOfPages": 1}})
            if request.url.host == 'jmrkpxyvei.a.trbcdn.net' and path.startswith('/medias/'):
                import io
                from PIL import Image

                self.photo_requests.append(str(request.url))
                photo = io.BytesIO()
                color = (sum(path.encode()) % 256,0,255)
                Image.new('RGB',(3,3),color).save(photo,format='PNG')
                return httpx.Response(self.photo_status,content=photo.getvalue(),headers={'Content-Type':'image/png'})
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


@pytest.mark.parametrize('bad_code', ['osm:node:1', 'A001\n', 'a001', '../A001'])
def test_exact_winelab_rejects_non_native_ids(bad_code):
    with pytest.raises(ValidationError):
        SearchRequest(query='вода', sources=['winelab'], winelab_store_id=bad_code)
    with pytest.raises(ValidationError):
        SearchRequest(query='вода', sources=['magnit','winelab'], winelab_store_id='A001')


@pytest.mark.asyncio
async def test_exact_winelab_cache_and_replay_stay_separate_by_pos(tmp_path, monkeypatch):
    from grocery.engine import Engine
    from grocery.models import SourceResult, Store

    engine = Engine(tmp_path)
    calls = []

    async def broad(*args):
        calls.append('broad')
        return SourceResult(source='winelab',status='ok')

    async def exact(request):
        code = request.winelab_store_id
        calls.append(code)
        return SourceResult(source='winelab',status='ok',stores=[Store(id=code,name='ВинЛаб')])

    monkeypatch.setitem(engine.pomerado.configured,'winelab',{})
    monkeypatch.setattr(engine.pomerado,'search',broad)
    monkeypatch.setattr(engine.providers['winelab'],'search',exact)
    regular = SearchRequest(query='вода',sources=['winelab'],refresh=False)
    assert 'winelab_store_id' not in regular.model_dump()
    requests = [SearchRequest.model_validate(regular.model_dump() | {'winelab_store_id':code})
                for code in ('A001','A002')]
    assert len({SearchJobs._fingerprint(req) for req in [regular,*requests]}) == 3
    try:
        assert not (await engine.run_source('winelab',regular)).stores
        for request in [*requests,requests[0]]:
            result = await engine.run_source('winelab',request)
            assert [store.id for store in result.stores] == [request.winelab_store_id]
        assert calls == ['broad','A001','A002']
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('case, used', [('matched', 6), ('address_changed', 1), ('moved', 1),
                                       ('selector_changed', 6), ('short_budget', 0)])
async def test_exact_winelab_job_only_reads_the_target_and_keeps_old_price_on_mismatch(tmp_path, monkeypatch, case, used):
    from datetime import datetime, timedelta, timezone
    import json

    from grocery import server
    from grocery.engine import Engine
    from grocery.models import Offer, SourceResult, Store

    native = NativeSessions(count=2)
    first, second = native.coords.values()
    native.coords = {'A001': first, 'A002': second}
    native.after_address_mismatch = case == 'selector_changed'
    monkeypatch.setattr(WinelabNative, 'default_client', staticmethod(native.client))
    store = Store(id='A001',name='ВинЛаб',address='Москва, Амурская, дом A001, корпус 3',
                  latitude=first[0],longitude=first[1])
    address = store.address if case != 'address_changed' else 'Москва, Амурская, дом A001, корпус 2'
    latitude = first[0] + .0004 if case == 'moved' else first[0]
    legacy = SearchRequest(query='вода',sources=['winelab'],per_source_limit=10,
                           location={'address':address,'latitude':latitude,'longitude':first[1],'radius_m':100})
    payload = legacy.model_dump() | {'winelab_store_id':store.id,'max_requests':5 if case=='short_budget' else 6}
    stamp = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
    previous = Offer(id='water',source='winelab',name='Вода питьевая 1,5 л',price_rub=70,
                     store=store,fulfillment='pickup',store_context_verified=True,observed_at=stamp,
                     price_context_method='winelab_pos_code_and_address_readback')
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps({
        'latitude':first[0],'longitude':first[1],'radius_m':100,'generated_at':stamp,'stores':[]}))
    engine = Engine(tmp_path)
    engine.coverage_journal.record(legacy,SourceResult(source='winelab',status='ok',offers=[previous],stores=[store]))
    monkeypatch.setattr(server,'engine',engine)
    monkeypatch.setattr(server,'jobs',SearchJobs(engine.search,storage_path=tmp_path/'search-jobs.sqlite3'))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://testserver') as client:
            path = '/api/search-jobs/start'
            headers = {'Idempotency-Key':'exact-branch-water'}
            result = (await client.post(path,json=payload,headers=headers)).raise_for_status().json()
            replay = (await client.post(path,json=payload,headers=headers)).raise_for_status().json()
            assert replay['search_id'] == result['search_id']
            quotes = (await client.get(f"/api/search/{result['search_id']}/catalog-prices")).raise_for_status().json()['offers']
            coverage = (await client.get('/api/coverage')).raise_for_status().json()
        assert result['request_budget']['used'] == used
        assert len(native.sessions) == int(bool(used))
        saved = engine.coverage_journal.data['branches']['winelab:A001']['last_price_example']
        row, = coverage['stores']
        published = row['price_evidence_by_scope']['branch_catalog']
        assert row['id'] == 'A001' and published['observed_at'] == saved['observed_at']
        assert published['price_rub'] == saved['price_rub']
        check = next(row for row in result['sources'] if row['source']=='winelab')
        if case == 'matched':
            quote, = quotes
            assert quote['store']['id'] == 'A001' and quote['price_rub'] == 80
            assert quote['observed_at'] == saved['observed_at'] and quote['availability'] == 'confirmed'
        else:
            assert not quotes and saved['observed_at'] == stamp and saved['price_rub'] == 70
            assert check['error_code'] == ('request_budget' if case == 'short_budget' else 'store_context_unverified')
        if used:
            session, = native.sessions
            assert session['posts'] == (['A001'] if used == 6 else [])
            assert session['readbacks'] == (2 if used == 6 else 0)
    finally:
        await engine.transport.close()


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


def test_conflicting_base_prices_do_not_yield_a_package_price():
    p = product()
    p["volumePrices"].append(dict(p["volumePrices"][0],value=125))
    assert ordinary_price(p) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_boundary", [False, True])
async def test_resume_rechecks_the_ordered_winelab_page_before_reading_two_more(changed_boundary):
    native = NativeSessions(count=1)
    native.unset_page_metadata = True
    native.page_products = [[dict(product(),code=sku) for sku in page] for page in (("a","b"),("c","d"),("e",))]
    reader = WinelabNative(native.client)
    request = SearchRequest(query="вода",per_source_limit=10)
    initial = await reader.search(request)
    state, = initial.browser_evidence["pagination"]
    assert state["next_offset"]==2 and state["winelab_next_page"]==1
    assert state["boundary_ids"]==["a","b"]
    if changed_boundary:
        native.page_products[0].reverse()
    budget = Budget(8)
    token = current_budget.set(budget)
    try:
        result = await reader.continue_catalog(request,state,max_pages=2)
    finally:
        current_budget.reset(token)
    assert native.sessions[-1]["readbacks"]==2
    if changed_boundary:
        assert native.sessions[-1]["pages"]==[1]
        assert result.error_code=="page_changed" and not result.offers
        assert result.browser_evidence["pagination_restart_store_id"]=="P0"
        assert not result.browser_evidence["pagination"]
        assert result.browser_evidence["read_failure"]=={
            "stage":"boundary","cause":"sku_order_changed","page":1,"old_rows":2,"new_rows":2,"overlap":2}
    else:
        assert native.sessions[-1]["pages"]==[1,2,3] and budget.used==8
        done, = result.browser_evidence["pagination"]
        assert done["pages_read"]==2 and done["next_offset"] is None
        assert done["product_ids"]==["c","d","e"]
        assert [o.catalog_product_id for o in result.catalog_price_evidence]==["c","d","e"]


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
