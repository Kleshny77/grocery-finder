from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
import json
import sqlite3
import time
from types import SimpleNamespace
import httpx
import pytest

from grocery.budget import BudgetExceeded
from grocery.kb_mobile import KBMobile, shop_offer, CatalogError
from grocery.models import SearchRequest, SourceResult, Store
from grocery.product_media import saved_photo
from tests.retail_requests import retail_search_request


STORE = Store(id='3743488', name='К&Б', address='ул. Амурская, 1А, к. 2',
    latitude=55.807897, longitude=37.758755, distance_m=97)
PRODUCT = dict(product_id=32988, name='Мороженое Мишка на полюсе', measure='100 г', price=1, hidden_price=True)
SHOP = dict(shop_id=21126, name=STORE.address, latitude=STORE.latitude, longitude=STORE.longitude, price='59.99')
PHOTO = ('https://img.retail-kb.kbapp.ru/i/' + 'a'*32 + '/450x1200/cc/cc/' + 'c'*32 + '.jpg')
IN_STOCK = dict(available_shop=True, quantity=18, desc_quantity='Больше 10 шт')


def test_only_exact_branch_price_is_used_and_city_price_never_substituted():
    offer = shop_offer(PRODUCT, SHOP, STORE, '21126', '2026-11-15T10:00:00Z')
    assert offer.price_rub == 59.99 and offer.unit_price == 599.9
    assert offer.store_context_verified and offer.stock is None and offer.nutrition.basis == 'unknown'
    for change in [dict(price=0), dict(price=None), dict(price=True), dict(price='от 49,99'),
                   dict(hidden_price=True), dict(shop_id=17508),
                   dict(name='ул. Амурская, 1А, к. 3'), dict(latitude=55.9)]:
        assert shop_offer(PRODUCT, dict(SHOP, **change), STORE, '21126', 'now') is None


def test_mobile_photo_binding_requires_an_explicit_matching_package():
    item = dict(PRODUCT, img=PHOTO)
    offer = shop_offer(item, SHOP, STORE, '21126', '2026-11-15T10:00:00Z')
    proof = saved_photo(offer)
    assert proof['images'] == [PHOTO] and proof['package_measure'] == '100 г'
    assert 'verification' not in proof
    piece = shop_offer(dict(item, measure='1 шт'), SHOP, STORE, '21126', '2026-11-15T10:00:00Z')
    assert piece.amount_unit == 'piece' and saved_photo(piece)['package_measure'] == '1 шт'
    for changed in (
        dict(name=PRODUCT['name']+' 200 г'), dict(measure=32988), dict(measure='100/200 г'),
        dict(img='https://outside.example/image.jpg'), dict(img=PHOTO+'?variant=other'),
    ):
        offer = shop_offer(dict(item, **changed), SHOP, STORE, '21126', '2026-11-15T10:00:00Z')
        assert saved_photo(offer) is None
    for altered in ('200 г', '100 мл'):
        offer = shop_offer(item, SHOP, STORE, '21126', '2026-11-15T10:00:00Z')
        offer.metrics['product_photo']['package_measure'] = altered
        assert saved_photo(offer) is None


@pytest.mark.parametrize(('published', 'expected', 'reason'), [
    (IN_STOCK, 'in_stock', None),
    (dict(available_shop=True, quantity=2, desc_quantity='Не более 3 шт'), 'limited', None),
    (dict(available_shop=True, quantity=4, desc_quantity='От 4 до 10 шт'), 'in_stock', None),
    (dict(available_shop=False, quantity=1, desc_quantity='Не более 3 шт'), 'unknown', 'availability_signals_conflict'),
    (dict(available_shop=True, quantity=1, desc_quantity='Больше 10 шт'), 'unknown', 'availability_signals_conflict'),
    (dict(available_shop=True, quantity='18', desc_quantity='Больше 10 шт'), 'unknown', 'availability_signals_missing'),
    (dict(available_shop=False, quantity=0, desc_quantity='Нет в наличии'), 'unknown', 'availability_signals_missing'),
])
def test_kb_stock_comes_from_agreeing_signals_in_the_exact_branch_row(published, expected, reason):
    from grocery.kb_mobile import store_results
    from grocery.offer_state import catalog_availability_observation

    product = dict(PRODUCT, product_id=str(PRODUCT['product_id']))
    now = datetime.now(timezone.utc)
    data = dict(PRODUCT, shops=[dict(SHOP, **published)])
    _, offer, gap, card = store_results(data, product, {'21126':STORE}, now.isoformat())[0]
    assert gap is None and offer.stock is None and offer.availability == 'unknown'
    assert card['published_availability'] == expected and card.get('availability_reason') == reason
    assert 'quantity' not in card and card['physical_stock_verified'] is False
    assert (card['name'],card['package_amount'],card['package_unit']) == (PRODUCT['name'],100,'g')
    projected = catalog_availability_observation(offer.model_dump(), as_of=now)
    assert projected['state'] == ('unknown' if expected=='unknown' else 'available') and projected['fresh']
    assert not catalog_availability_observation(offer.model_dump(), as_of=now+timedelta(minutes=6))['fresh']
    rewritten = offer.model_copy(update={'amount':200})
    assert catalog_availability_observation(rewritten.model_dump(), as_of=now) is None
    offer.metrics['catalog_availability']['store_address'] = 'Москва, другой филиал'
    assert catalog_availability_observation(offer.model_dump(), as_of=now) is None


@pytest.mark.asyncio
async def test_selected_kb_card_uses_the_same_addressed_availability_and_rejects_another_product():
    from grocery.selected_refresh import read_kb

    old = shop_offer(PRODUCT, SHOP, STORE, '21126', '2026-11-15T10:00:00Z')

    class Reader:
        def __init__(self):
            self.name = PRODUCT['name']

        async def get(self, _client, route, **params):
            if '/shops/find' in route:
                return {'shops':[SHOP]}
            if route.startswith('/v2/products/'):
                return PRODUCT
            return dict(PRODUCT, name=self.name, shops=[dict(SHOP, **IN_STOCK)])

    reader = Reader()
    current = await read_kb(reader, None, old)
    assert current.metrics['catalog_availability']['published_quantity_range'] == 'Больше 10 шт'
    assert current.stock is None
    reader.name = 'Другой продукт'
    assert await read_kb(reader, None, old) is None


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
        result = await Reader(SimpleNamespace(runtime=tmp_path, http=http)).read_catalog(None, retail_search_request(query='мороженое'))
    assert len(result.offers) == 1 and result.offers[0].amount == 100
    assert result.offers[0].store.id == STORE.id and result.read_method == 'api'
    evidence = result.browser_evidence
    assert evidence['branches'][0]['matched'] == 1 and evidence['hidden_price_count'] == 1
    assert evidence['unpriced_products'][0]['store_ids'] == [STORE.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'expected_error'), [
    ('listed', None), ('mobile_id', None), ('missing', 'shop_not_listed'),
    ('changed_address', 'shop_context_unverified'), ('duplicate_code', 'shop_context_unverified'),
])
async def test_exact_store_search_job_checks_directories_before_any_quote(tmp_path, monkeypatch, case, expected_error):
    from grocery import server
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs

    calls = []
    neighbor = dict(SHOP, shop_id=21127, name='ул. Амурская, 1А, к. 3')
    web_branch = dict(id=STORE.id, shopNum=21126, address=STORE.address, lat=STORE.latitude, lng=STORE.longitude)
    web_neighbor = dict(web_branch, id='998', shopNum=21127, address=neighbor['name'])
    web_rows = [web_neighbor]
    if case != 'missing':
        web_rows.append(dict(web_branch, address=neighbor['name']) if case == 'changed_address' else web_branch)
    if case == 'duplicate_code':
        web_rows.append(dict(web_branch, id='999'))

    def public_directory(request):
        calls.append('web')
        return httpx.Response(200, json=web_rows)

    @asynccontextmanager
    async def open_guest(_):
        yield object()

    async def mobile(_reader, _client, route, **params):
        if route.startswith('/v1/shops/find'):
            calls.append('mobile')
            return {'shops': [neighbor] if case == 'missing' else [neighbor, SHOP]}
        if route == '/v1/products/search/':
            calls.append('search')
            return [dict(PRODUCT, img=PHOTO, back_label_img=PHOTO.replace('c'*32, 'd'*32))]
        calls.append('quote')
        assert params == {'shop_ids[0]': '21126'}
        return dict(PRODUCT, shops=[dict(neighbor, price=1), SHOP])

    monkeypatch.setattr(KBMobile, 'client', open_guest)
    monkeypatch.setattr(KBMobile, 'get', mobile)
    store_id = 'mobile:21126' if case == 'mobile_id' else STORE.id
    req = retail_search_request(query='мороженое', sources=['krasnoe_beloe'], kb_store_id=store_id,
                                location={'address':STORE.address, 'latitude':STORE.latitude,
                                          'longitude':STORE.longitude, 'radius_m':100})
    engine = Engine(tmp_path)
    engine.coverage_journal.record(req, SourceResult(source='krasnoe_beloe', status='ok', offers=[
        shop_offer(PRODUCT, dict(SHOP, price=79.99), STORE, '21126', '2026-11-15T10:00:00Z'),
    ], stores=[STORE], observed_at='2026-11-15T10:00:00Z'))
    await engine.transport.http.aclose()
    engine.transport.http = httpx.AsyncClient(transport=httpx.MockTransport(public_directory))
    monkeypatch.setattr(server, 'engine', engine)
    monkeypatch.setattr(server, 'jobs', SearchJobs(engine.search))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://testserver') as client:
            response = (await client.post('/api/search-jobs/start', json=req.model_dump())).raise_for_status().json()
            if response.get('status') == 'running':
                response = (await client.get('/api/search-jobs/'+response['job_id'])).raise_for_status().json()
        offers = response['groups']['nearby_catalog']
        source = next(row for row in response['sources'] if row['source'] == 'krasnoe_beloe')
        if expected_error:
            assert calls == ['mobile','web'] and not offers and source['error_code'] == expected_error
            branch, = source['last_check']['browser_evidence']['branches']
            state = 'directory_not_listed' if case == 'missing' else 'context_mismatch'
            assert (branch['store_id'], branch['state']) == (STORE.id, state)
            saved = engine.coverage_journal.data['branches']['krasnoe_beloe:'+STORE.id]
            assert saved['last_attempt']['state'] == state
            assert saved['last_price_example']['observed_at'] == '2026-11-15T10:00:00Z'
            assert saved['last_price_example']['price_rub'] == 79.99
        else:
            expected_calls = ['mobile','search','quote'] if case == 'mobile_id' else ['mobile','web','search','quote']
            assert calls == expected_calls
            offer, = offers
            assert offer['store']['id'] == store_id and offer['price_rub'] == 59.99 and offer['stock'] is None
            photo = offer['metrics']['product_photo']
            assert photo['sku'] == offer['catalog_product_id'] and photo['images'] == [PHOTO]
            assert photo['package_measure'] == '100 г' and photo['observed_at'] <= offer['observed_at']
    finally:
        await engine.transport.close()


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
        result = await Reader(SimpleNamespace(runtime=tmp_path, http=http)).read_catalog(None, retail_search_request(query='мороженое'))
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
        exact = dict(PRODUCT, product_id=sku, shops=[dict(SHOP, **IN_STOCK)])
        if sku == 101:
            exact['shops'].append(dict(branches[1], **IN_STOCK, hidden_price=True, price=44))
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
        assert earlier['mobile:21127']['sku_card_observations']['101']['published_availability'] == 'in_stock'
        assert earlier['mobile:21128']['sku_card_observations'] == {}
        kb = next(row for row in initial['sources'] if row['source']=='krasnoe_beloe')
        unpriced = kb['last_check']['browser_evidence']['unpriced_products'][0]['catalog_availability_by_store']
        assert unpriced['mobile:21127']['published_quantity_range'] == 'Больше 10 шт'
        assert first_offer['metrics']['catalog_availability']['state'] == 'available'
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
        statuses = {p['store']['id']:p for p in depth}
        assert statuses['mobile:21127']['freshness']['catalog_availability']['available'] == 1
        assert statuses['mobile:21127']['freshness']['price']['unknown'] == 3
        assert statuses['mobile:21128']['freshness']['catalog_availability']['unknown'] == 3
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
    code, offer, gap, card = store_results(data,product,{'21126':STORE},'now')[0]
    assert code=='21126' and offer is None and gap=='ambiguous_shop_rows' and card is None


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


class KBCategoryAPI:
    """The city listing has no branch prices; only where_buy can disclose them."""
    def __init__(self, *, failure=None):
        self.failure = failure
        self.initial = True
        self.pages, self.lookups, self.categories = [], [], 0
        self.products = [dict(PRODUCT, product_id=sku, name=f'Шоколад Марка {sku}',
                              type='product', price=1, hidden_price=True) for sku in range(101, 126)]

    async def get(self, _reader, _client, route, **params):
        if route.startswith('/v1/shops/find'):
            return {'shops': [dict(SHOP, city_id=664)]}
        if route == '/v1/products/categories/':
            assert params == {'city_id': 664}
            self.categories += 1
            return {'categories': [{'category_id': 100101, 'parent_id': 0, 'name': 'Шоколад, конфеты'}],
                    'parentId': 0}
        if route == '/v1/products/':
            offset = params['offset']
            assert params == {'city_id': 664, 'category_id': 100101, 'limit': 24, 'offset': offset}
            assert offset in (0, 24)
            self.pages.append(offset)
            if self.failure == 'rate_limited' and offset == 24:
                _reader.session = {'retry_after': time.time()+900}
                raise CatalogError('fixture cooldown','rate_limited',retry_after=_reader.session['retry_after'])
            rows = [dict(product) for product in self.products[offset:offset+24]]
            if self.failure == 'head' and len(self.pages) == 3:
                rows[0], rows[1] = rows[1], rows[0]
            if self.failure == 'duplicate' and offset == 24:
                rows[0] = dict(self.products[0])
            return {'count': 26 if self.failure == 'count' and offset == 24 else 25, 'products': rows}
        assert '/products/search/' not in route, 'A category must never fall back to a keyword search'
        assert route.startswith('/v1/products/') and route.endswith('/where_buy/664')
        assert params == {'shop_ids[0]': '21126'}
        sku = int(route.split('/')[-3])
        self.lookups.append(sku)
        if self.initial and sku == 102:
            raise BudgetExceeded('fixture stops after the first exact branch price')
        product = self.products[sku-101]
        return dict(product, shops=[dict(SHOP, price='59.99' if self.initial else str(sku))])

    def install(self, monkeypatch):
        fixture = self
        @asynccontextmanager
        async def open_guest(_reader):
            yield object()
        async def get(reader, client, route, **params):
            return await fixture.get(reader, client, route, **params)
        monkeypatch.setattr(KBMobile, 'client', open_guest)
        monkeypatch.setattr(KBMobile, 'get', get)

    @staticmethod
    def web(request):
        assert request.url.path == '/api/cities/878/shops/'
        return httpx.Response(200, json=[dict(id=STORE.id, shopNum='21126', address=STORE.address,
            lat=STORE.latitude, lng=STORE.longitude)])


def kb_category_request(query):
    return SearchRequest(query=query, sources=['krasnoe_beloe'],
        location={'latitude': STORE.latitude, 'longitude': STORE.longitude, 'radius_m': 100})


def kb_saved_passes(runtime):
    with sqlite3.connect(runtime/'catalog-progress.sqlite3') as db:
        return [json.loads(data) for data, in db.execute('SELECT data FROM passes')]


@pytest.mark.asyncio
@pytest.mark.parametrize('query', ['категория Шоколад, конфеты', 'категория 100101'])
async def test_kb_city_category_reopens_branch_prices_without_repeating_city_discovery(tmp_path, monkeypatch, query):
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    fixture = KBCategoryAPI()
    fixture.install(monkeypatch)
    req = kb_category_request(query)
    initial = Engine(tmp_path)
    await initial.transport.http.aclose()
    initial.transport.http = httpx.AsyncClient(transport=httpx.MockTransport(fixture.web))
    try:
        response = await initial.search(req)
        saved, = initial.catalog_queue.rows()
        state = saved['state']
        category = state['kb_city_category']
        assert fixture.pages == [0, 24, 0] and fixture.categories == 1 and fixture.lookups == [101, 102]
        assert state['scope'] == 'city_category_then_mobile_store_prices' and state['next_offset'] == 1
        assert category['category_id'] == 100101 and category['city_id'] == 664 and category['total'] == 25
        assert category['title'] == 'Шоколад, конфеты' and category['complete'] and category['head_verified']
        assert category['ids'] == list(map(str, range(101, 126)))
        first_offer, = response['groups']['nearby_catalog']
        assert first_offer['catalog_product_id'] == '101' and first_offer['price_rub'] == 59.99
        assert first_offer['store']['id'] == STORE.id and first_offer['store_context_verified']
        city, = [row for row in kb_saved_passes(tmp_path) if row['store']['id'] == 'kb-city:664']
        assert city['scope'] == 'published_city_category' and city['complete'] and city['total'] == 25
        assert len(city['ids']) == 25 and not city.get('sku_prices')
        branch, = [row for row in kb_saved_passes(tmp_path) if row['store']['id'] == STORE.id]
        proof = branch['sku_prices']['101']
        assert proof['observed_at'] == first_offer['observed_at'] and proof['price_rub'] == 59.99
        assert branch['total'] is None and not branch['complete']
    finally:
        await initial.transport.close()

    fixture.initial = False
    engine = Engine(tmp_path)
    await engine.transport.http.aclose()
    engine.transport.http = httpx.AsyncClient(transport=httpx.MockTransport(fixture.web))
    app, jobs = FastAPI(), SearchJobs(engine.search)
    install(app, engine, jobs)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
            for _ in range(2):
                result = (await api.post('/api/catalog-queue/continue', json={
                    'queue_id': saved['id'], 'max_pages': 3})).raise_for_status().json()
                while result.get('status') == 'running':
                    result = (await api.get(f"/api/catalog-queue/jobs/{result['job_id']}")).raise_for_status().json()
            published = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        current = engine.catalog_queue.get(saved['id'])
        assert current['status'] == 'complete' and current['state']['next_offset'] is None
        assert current['seen_ids'] == list(map(str, range(101, 126)))
        assert fixture.pages == [0, 24, 0] and fixture.categories == 1
        assert fixture.lookups == [101, 102, *range(102, 126)]
        city_after, = [row for row in kb_saved_passes(tmp_path) if row['store']['id'] == 'kb-city:664']
        assert city_after == city  # Frozen city evidence is not refreshed by later branch lookups.
        branch, = [row for row in kb_saved_passes(tmp_path) if row['store']['id'] == STORE.id]
        assert branch['sku_prices']['101'] == proof and len(branch['sku_prices']) == 25
        assert all(value['price_rub'] != 1 for value in branch['sku_prices'].values())
        assert branch['scope'] == 'city_category_then_mobile_store_prices'
        assert branch['total'] is None and not branch['complete'] and branch['end_reached']
        assert all(not row['full_assortment_verified'] for row in published)
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['head', 'count', 'duplicate', 'unsupported'])
async def test_kb_city_category_refuses_unstable_or_unsupported_listing(tmp_path, monkeypatch, failure):
    fixture = KBCategoryAPI(failure=failure)
    fixture.install(monkeypatch)
    query = 'категория 999999' if failure == 'unsupported' else 'категория 100101'
    async with httpx.AsyncClient(transport=httpx.MockTransport(fixture.web)) as http:
        result = await KBMobile(SimpleNamespace(runtime=tmp_path, http=http)).search(kb_category_request(query))
    assert result.error_code and not result.offers and not result.catalog_price_evidence
    assert not fixture.lookups
    assert fixture.pages == ([] if failure == 'unsupported' else [0, 24, 0] if failure == 'head' else [0, 24])
    signal = result.browser_evidence.get('city_category') or {}
    assert not signal.get('complete') and not signal.get('head_verified')


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', ['head', 'rate_limited'])
async def test_kb_incomplete_city_scan_keeps_evidence_and_respects_lookup_gate(tmp_path, monkeypatch, stop):
    from grocery.catalog_queue import scheduled_at
    from grocery.engine import Engine

    fixture = KBCategoryAPI(failure=stop)
    fixture.install(monkeypatch)
    req = kb_category_request('категория 100101')
    engine = Engine(tmp_path)
    await engine.transport.http.aclose()
    engine.transport.http = httpx.AsyncClient(transport=httpx.MockTransport(fixture.web))
    try:
        await engine.search(req)
        saved, = engine.catalog_queue.rows()
        city, = kb_saved_passes(tmp_path)
        assert not fixture.lookups and saved['status']=='paused'
        assert city['scope']=='published_city_category' and city['total']==25 and not city['complete']
        assert len(city['ids'])==(24 if stop=='rate_limited' else 25)
        if stop == 'rate_limited':
            assert scheduled_at(saved,{}) == saved['retry_after'] >= saved['state']['kb_retry_after']
            assert saved['retry_after'] > time.time()
        else:
            assert scheduled_at(saved,{}) is None
            fixture.failure = None
            await engine.search(req.model_copy(update={'refresh':True}))
            found = engine.catalog_queue.get(saved['id'])
            assert found['state']['kb_city_category']['complete'] and found['state']['next_offset']==1
            city, = [row for row in kb_saved_passes(tmp_path) if row['scope']=='published_city_category']
            assert city['complete'] and city['published_category']['head_verified']
            assert fixture.lookups == [101,102]
    finally:
        await engine.transport.close()
