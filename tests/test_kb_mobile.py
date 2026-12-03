from contextlib import asynccontextmanager
from email.utils import formatdate
import json
import sqlite3
from types import SimpleNamespace
import httpx
import pytest

from grocery.budget import BudgetExceeded
from grocery.kb_mobile import KBMobile, shop_offer, CatalogError
from grocery.models import SearchRequest, Store


STORE = Store(id='3743488', name='К&Б', address='ул. Амурская, 1А, к. 2',
    latitude=55.807897, longitude=37.758755, distance_m=97)
PRODUCT = dict(product_id=32988, name='Мороженое Мишка на полюсе', measure='100 г', price=1, hidden_price=True)
SHOP = dict(shop_id=21126, name=STORE.address, latitude=STORE.latitude, longitude=STORE.longitude, price='59.99')


def test_only_exact_branch_price_is_used_and_city_price_never_substituted():
    offer = shop_offer(PRODUCT, SHOP, STORE, '21126', '2026-11-15T10:00:00Z')
    assert offer.price_rub == 59.99 and offer.unit_price == 599.9
    assert offer.store_context_verified and offer.stock is None and offer.nutrition.basis == 'unknown'
    for change in [dict(price=0), dict(price=None), dict(price=True), dict(price='от 49,99'),
                   dict(hidden_price=True), dict(shop_id=17508),
                   dict(name='ул. Амурская, 1А, к. 3'), dict(latitude=55.9)]:
        assert shop_offer(PRODUCT, dict(SHOP, **change), STORE, '21126', 'now') is None


@pytest.mark.asyncio
async def test_public_directories_are_joined_and_hidden_prices_stay_separate(tmp_path):
    def web(request):
        return httpx.Response(200, json=[dict(id=STORE.id, shopNum='21126', address=STORE.address,
            lat=STORE.latitude, lng=STORE.longitude)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(web)) as http:
        class Reader(KBMobile):
            async def get(self, client, route, **params):
                if 'shops/find' in route:
                    return {'shops':[dict(SHOP, city_id=664)]}
                if 'products/search' in route:
                    assert params.get('city_id') == 664 and 'shop_id' not in params
                    return [PRODUCT, dict(PRODUCT, product_id=10, name='Мороженое без раскрытой цены')]
                if '/32988/' in route:
                    assert params == {'shop_ids[0]':'21126'}
                    return dict(PRODUCT, shops=[SHOP], measure=32988)  # Retailer's broken where_buy measure.
                return dict(product_id=10, name='Мороженое без раскрытой цены', shops=[dict(SHOP, price=None,hidden_price=True)])
        result = await Reader(SimpleNamespace(runtime=tmp_path, http=http)).read_catalog(None, SearchRequest(query='мороженое'))
    assert len(result.offers) == 1 and result.offers[0].amount == 100
    assert result.offers[0].store.id == STORE.id and result.read_method == 'api'
    evidence = result.browser_evidence
    assert evidence['branches'][0]['matched'] == 1 and evidence['hidden_price_count'] == 1
    assert evidence['unpriced_products'][0]['store_ids'] == [STORE.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped_by_budget", [False, True])
async def test_later_failure_keeps_prior_confirmed_prices_without_inventing_rest(tmp_path, stopped_by_budget):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(503))) as http:
        class Reader(KBMobile):
            async def get(self, client, route, **params):
                if 'shops/find' in route:return {'shops':[SHOP]}
                if 'products/search' in route:return [PRODUCT, dict(PRODUCT, product_id=10)]
                if '/32988/' in route:return dict(PRODUCT, shops=[SHOP])
                if stopped_by_budget:
                    raise BudgetExceeded('catalog request limit')
                raise CatalogError('read refused')
        result = await Reader(SimpleNamespace(runtime=tmp_path, http=http)).read_catalog(None, SearchRequest(query='мороженое'))
    assert result.status == 'partial' and len(result.offers) == 1
    assert result.offers[0].store.id == 'mobile:21126'
    if stopped_by_budget:
        assert result.error_code == 'request_budget'
        assert result.browser_evidence['checked_products'] == 1
        assert result.browser_evidence['branches'][0]['state'] == 'offers'
    else:
        assert result.browser_evidence['failed_products'] == ['10']


@pytest.mark.asyncio
@pytest.mark.parametrize('expired_status', [401, 205])
async def test_expired_anonymous_session_is_renewed_once_and_saved_privately(tmp_path, expired_status):
    import json
    calls = []
    def handler(request):
        calls.append(request.method)
        if request.method == 'POST':
            assert request.url.path == '/api/v1/users/registration/'
            assert 'Authorization' not in request.headers and not request.content
            return httpx.Response(201, json={'success':True,'result':{'access_token':'test-only-guest-token'}})
        if len(calls) == 1:return httpx.Response(expired_status)
        assert request.headers['Authorization'] == 'Bearer test-only-guest-token'
        return httpx.Response(200, json={'success':True,'result':{'shops':[]}})
    reader = KBMobile(SimpleNamespace(runtime=tmp_path))
    reader.session, reader.renewed = {'user_agent':'test'}, False
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={'Authorization':'Bearer expired'}) as client:
        assert await reader.get(client, '/v1/shops/find_by_city/664') == {'shops':[]}
    assert calls == ['GET','POST','GET'] and reader.path.stat().st_mode & 0o777 == 0o600
    assert json.loads(reader.path.read_text())['access_token'] == 'test-only-guest-token'


@pytest.mark.asyncio
async def test_205_uses_token_returned_by_service_for_same_endpoint(tmp_path):
    import json
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == 'GET'
        if len(calls) == 1:
            return httpx.Response(205, json={'success': True, 'result': {
                'access_token': 'test-only-rotated-token', 'refreshed_token': True}})
        assert request.headers['Authorization'] == 'Bearer test-only-rotated-token'
        return httpx.Response(200, json={'success': True, 'result': {'shops': []}})

    reader = KBMobile(SimpleNamespace(runtime=tmp_path))
    reader.session, reader.renewed = {'access_token': 'test-only-old-token'}, False
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await reader.get(client, '/v1/products/32988/where_buy/664', **{'shop_ids[0]': '21126'}) == {'shops': []}
    assert len(calls) == 2 and calls[0].url == calls[1].url
    assert reader.path.stat().st_mode & 0o777 == 0o600
    assert json.loads(reader.path.read_text())['access_token'] == 'test-only-rotated-token'


@pytest.mark.asyncio
@pytest.mark.parametrize('rate_limit_at', ['catalog','registration'])
async def test_http_429_is_persisted_and_blocks_another_search_before_network(tmp_path, monkeypatch, rate_limit_at):
    import grocery.kb_mobile as mobile

    stamp = 1800000000
    monkeypatch.setattr(mobile.time,'time',lambda:stamp)
    calls = []

    def handler(request):
        calls.append(request)
        retry = '1800' if rate_limit_at=='catalog' else formatdate(stamp+1800,usegmt=True)
        return httpx.Response(429,headers={'Retry-After':retry})

    reader = KBMobile(SimpleNamespace(runtime=tmp_path))
    reader.session, reader.renewed = {}, False
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(CatalogError) as rejected:
            if rate_limit_at=='catalog':
                await reader.get(client,'/v1/products/search/')
            else:
                await reader.register_guest(client,reader.session)
    assert rejected.value.code=='rate_limited' and rejected.value.retry_after==stamp+1800
    assert len(calls)==1

    def fail_if_opened(**kwargs):
        pytest.fail('A new client opened during the vendor cooldown')

    monkeypatch.setattr(mobile,'BudgetClient',fail_if_opened)
    reopened = KBMobile(SimpleNamespace(runtime=tmp_path))
    search = await reopened.search(SearchRequest(query='мороженое'))
    assert search.error_code=='rate_limited' and search.browser_evidence['retry_after']==stamp+1800


@pytest.mark.asyncio
@pytest.mark.parametrize('first_stop', ['budget','bad_sku','invalid_row'])
async def test_kb_manifest_resumes_and_preserves_each_branch_outcome(tmp_path, monkeypatch, first_stop):
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    branches = [
        SHOP,
        dict(SHOP, shop_id=21127, name='ул. Амурская, 1А, к. 3'),
        dict(SHOP, shop_id=21128, name='ул. Амурская, 1А, к. 4'),
    ]
    manifest = [dict(PRODUCT, product_id=sku) for sku in (101,102,103)]
    calls = []
    start = True

    @asynccontextmanager
    async def open_guest(_):
        yield object()

    async def mobile(_reader, _client, route, **params):
        if route.startswith('/v1/shops/find'):
            calls.append('directory')
            return {'shops':branches}
        if route == '/v1/products/search/':
            calls.append('search')
            return manifest
        sku = int(route.split('/')[-3])
        calls.append(sku)
        assert params == {'shop_ids[0]':'21126','shop_ids[1]':'21127','shop_ids[2]':'21128'}
        exact = dict(PRODUCT, product_id=sku, shops=[SHOP])
        if sku == 101:
            exact['shops'].append(dict(branches[1],hidden_price=True,price=44))
        if start and sku == 102:
            if first_stop == 'budget':
                raise BudgetExceeded
            if first_stop == 'bad_sku':
                return dict(exact,product_id=999)
            return dict(exact,shops=[SHOP,None])
        return exact

    monkeypatch.setattr(KBMobile,'client',open_guest)
    monkeypatch.setattr(KBMobile,'get',mobile)
    req = SearchRequest(query='мороженое',sources=['krasnoe_beloe'],
                        location={'latitude':STORE.latitude,'longitude':STORE.longitude,'radius_m':100})

    def per_store_prices():
        with sqlite3.connect(tmp_path/'catalog-progress.sqlite3') as db:
            rows = [json.loads(data) for data, in db.execute('SELECT data FROM passes')]
        return {row['store']['id']:row for row in rows}

    engine = Engine(tmp_path)
    await engine.transport.http.aclose()
    engine.transport.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(503)))
    try:
        initial = await engine.search(req)
        saved, = engine.catalog_queue.rows()
        assert saved['state']['next_offset'] == 1 and saved['seen_ids']==['101']
        assert len(initial['groups']['nearby_catalog']) == 1
        first_offer, = initial['groups']['nearby_catalog']
        assert first_offer['catalog_product_id'] == '101'
        earlier = per_store_prices()
        proof = earlier['mobile:21126']['sku_prices']['101']
        assert proof['observed_at']==first_offer['observed_at']
        assert earlier['mobile:21127']['sku_price_gaps'] == {'101':'hidden_price'}
        assert earlier['mobile:21128']['sku_price_gaps'] == {'101':'shop_not_returned'}
        assert not earlier['mobile:21127']['sku_prices'] and not earlier['mobile:21128']['sku_prices']
        assert calls == ['directory','search',101,102]
        if first_stop != 'budget':
            # The failure is recoverable after the scheduler's normal backoff.
            with sqlite3.connect(engine.catalog_queue.path) as db:
                data = dict(saved,retry_after=0)
                db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(data),saved['id']))
    finally:
        await engine.transport.close()

    start = False
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as api:
            continued = (await api.post('/api/catalog-queue/continue',json={'queue_id':saved['id']})).json()
            while continued.get('status')=='running':
                continued = (await api.get(f"/api/catalog-queue/jobs/{continued['job_id']}")).json()
            depth = (await api.get('/api/catalog-progress')).json()['passes']
        assert calls == ['directory','search',101,102,'directory',102,103]
        assert continued['continuation']['cursor']['next_offset'] is None
        assert {o['catalog_product_id'] for o in continued['groups']['nearby_catalog']} == {'102','103'}
        row, = engine.catalog_queue.rows()
        assert row['status']=='complete' and row['seen_ids']==['101','102','103']
        assert row['unresolved_ids']==['101','102','103'] and not row['full_assortment_verified']
        assert len(depth)==3 and all(not p['complete'] and p['total'] is None and p['end_reached'] for p in depth)
        retained = per_store_prices()
        assert retained['mobile:21126']['sku_prices']['101']==proof
        assert retained['mobile:21127']['sku_price_gaps']['101']=='hidden_price'
        assert retained['mobile:21128']['sku_price_gaps']['101']=='shop_not_returned'
        assert not retained['mobile:21127']['sku_prices']
        engine.catalog_queue.record(req,saved['state'],advance=True)
        assert retained==per_store_prices()
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_kb_scope_change_does_not_consume_next_sku(tmp_path, monkeypatch):
    reader = KBMobile(SimpleNamespace(runtime=tmp_path))
    key = reader.manifest(SearchRequest(query='мороженое'), {str(SHOP['shop_id']):STORE}, [], True)
    calls = []

    async def directory(_client):
        calls.append('directory')
        return [dict(SHOP,name='ул. Амурская, 1А, к. 3')]

    monkeypatch.setattr(reader,'directory',directory)
    with pytest.raises(CatalogError) as error:
        await reader.continue_catalog(None,SearchRequest(query='мороженое'),key)
    assert error.value.code=='store_scope_changed' and calls==['directory']


def test_kb_duplicate_rows_are_unresolved_even_for_two_valid_numbers():
    from grocery.kb_mobile import store_results
    product = {'product_id':str(PRODUCT['product_id']),'name':PRODUCT['name'],'measure':'100 г'}
    data = dict(PRODUCT,shops=[SHOP,dict(SHOP,price=50)])
    code, offer, gap = store_results(data,product,{'21126':STORE},'now')[0]
    assert code=='21126' and offer is None and gap=='ambiguous_shop_rows'


def test_kb_scopes_and_filters_do_not_merge_branch_progress(tmp_path):
    from grocery.catalog_queue import CatalogQueue
    from grocery.catalog_progress import CatalogProgress

    request = SearchRequest(query='мороженое')
    first = KBMobile.manifest(request,{'21126':STORE},[],True)
    other_store = STORE.model_copy(update={'id':'mobile:21127','address':'ул. Амурская, 1А, к. 3'})
    other_scope = KBMobile.manifest(request,{'21126':STORE,'21127':other_store},[],True)
    excluded = request.model_copy(update={'exclude':['шоколад']})
    filtered = KBMobile.manifest(excluded,{'21126':STORE},[],True)
    queue = CatalogQueue(tmp_path)
    for sku,state,req in [('101',first,request),('102',other_scope,request),('103',filtered,excluded)]:
        checkpoint = dict(state,product_ids=[sku],kb_batch_outcomes={'21126':{sku:'price_missing'}},
                          unresolved_product_ids=[sku],next_offset=None,total_index_hits=1)
        queue.record(req,checkpoint)
    assert len(queue.rows())==3
    passes = [row for row in CatalogProgress(tmp_path).rows() if row['store']['id']==STORE.id]
    assert len(passes)==3 and all(row['unique_products_read']==1 for row in passes)
