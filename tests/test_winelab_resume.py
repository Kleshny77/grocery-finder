import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import Budget, BudgetClient, current_budget
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import cursor_position
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.offer_state import availability_observation
from grocery.price_history import key
from grocery.shopping_api import install
from grocery.winelab import CONTEXT, WinelabNative
from tests.test_winelab import NativeSessions, product


class WinelabAPI:
    def __init__(self):
        self.coords = {f'P{i}': (55.8 + i * .0002, 37.75) for i in range(5)}
        self.sessions = []
        self.changed_final_address = None

    def client(self):
        code = None
        operations = []

        def handle(request):
            nonlocal code
            path = request.url.path
            if path == '/store-finder':
                assert request.url.params['sort'] == 'distance-asc'
                stores = [{'name': pos, 'latitude': lat, 'longitude': lon}
                          for pos, (lat, lon) in self.coords.items()]
                return httpx.Response(200, json={'data': stores, 'pages': 1})
            if path.startswith('/stores/'):
                code = path.split('/')[2]
                lat, lon = self.coords[code]
                self.sessions.append((code, operations))
                operations.append('details')
                return httpx.Response(200, json={
                    'name': code, 'active': True, 'geoPoint': {'latitude': lat, 'longitude': lon},
                    'address': {'formattedAddress': f'Москва, Тестовая улица, д. {code}, к. 3, 100000'},
                })
            assert code in self.coords
            if path == '/login/popup-form':
                operations.append('form')
                return httpx.Response(200, text='<input value="fixture-token" name="CSRFToken" type="hidden">')
            if path == '/store-finder/pos':
                assert request.method == 'POST'
                assert parse_qs(request.content.decode()) == {'storeId': [code], 'CSRFToken': ['fixture-token']}
                operations.append('select')
                return httpx.Response(200)
            if path == CONTEXT:
                after = 'search' in operations
                operations.append('verify_after' if after else 'verify_before')
                building = 2 if after and code == self.changed_final_address else 3
                return httpx.Response(200, json={
                    'currentPosName': code, 'favouritePosName': code,
                    'formattedAddress': f'Москва, Тестовая улица, д. {code}, к. {building}',
                })
            assert path == '/search/results'
            assert request.url.params['q'] == 'вода:relevance' and request.url.params['page'] == '1'
            operations.append('search')
            return httpx.Response(200, json={
                'results': [product()], 'pagination': {'numberOfPages': 1, 'totalNumberOfResults': 1},
            })

        return BudgetClient(transport=httpx.MockTransport(handle))


def stored_prices(engine):
    with engine.price_history.connect() as db:
        rows = db.execute('SELECT identity, observed, price FROM prices').fetchall()
    prices = {identity: (stamp, price) for identity, stamp, price in rows}
    assert len(prices) == len(rows)
    return prices


def stored_pass(runtime):
    with sqlite3.connect(runtime/'catalog-progress.sqlite3') as db:
        rows = [json.loads(data) for data, in db.execute('SELECT data FROM passes')]
    row, = rows
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize('address_changed', [False, True], ids=['verified', 'final-address-mismatch'])
async def test_winelab_queue_completes_only_pending_verified_branches(tmp_path, monkeypatch, address_changed):
    api = WinelabAPI()
    init = WinelabNative.__init__

    def test_client(self, client_factory=None):
        init(self, client_factory or api.client)

    monkeypatch.setattr(WinelabNative, '__init__', test_client)
    observed = datetime.now(timezone.utc)
    first_stamp = (observed - timedelta(seconds=30)).isoformat()
    next_stamp = observed.isoformat()
    stamp = first_stamp
    monkeypatch.setattr('grocery.winelab.now', lambda: stamp)
    request = SearchRequest(
        query='вода', sources=['winelab'], per_source_limit=10,
        location={'source': 'test', 'address': 'Москва, Тестовая улица, 9',
                  'latitude': 55.8, 'longitude': 37.75, 'radius_m': 200},
    )
    initial = Engine(tmp_path)
    budget = Budget(14)
    token = current_budget.set(budget)
    try:
        response = await initial.search(request)
        first, = initial._get_snapshot(response['search_id']).results
        assert first.status == 'partial' and first.error_code == 'request_budget'
        assert budget.used == 13
        assert {o.store.id for o in first.offers} == {'P0', 'P1'}
        assert all(o.store_context_verified and o.price_rub == 80 for o in first.offers)
        initial_prices = {key(o): (first_stamp, 80) for o in first.offers}
        assert stored_prices(initial) == initial_prices
        pending = {row['state']['store']['id']: row for row in initial.catalog_queue.rows()
                   if row['source'] == 'winelab' and row['status'] == 'pending'}
        assert set(pending) == {'P2', 'P3', 'P4'}
        assert all(row['state']['winelab_locator_only'] is True and row['state']['store']['address'] == ''
                   and not row['seen_ids'] and row['full_assortment_verified'] is False
                   for row in pending.values())
    finally:
        current_budget.reset(token)
        await initial.transport.close()

    stamp = next_stamp
    targets = ['P2'] if address_changed else ['P2', 'P3', 'P4']
    if address_changed:
        api.changed_final_address = 'P2'
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            async def continue_branch(saved):
                body = {'queue_id': saved['id'], 'expected_last_attempt': saved['last_attempt'],
                        'max_pages': 1, 'max_requests': 8, 'budget_seconds': 25}
                state = (await client.post('/api/catalog-queue/continue', json=body)).raise_for_status().json()
                job_id = state['job_id']
                while state.get('status') == 'running':
                    state = (await client.get(f'/api/catalog-queue/jobs/{job_id}')).raise_for_status().json()
                return state

            for code in targets:
                saved = pending[code]
                result = await asyncio.wait_for(continue_branch(saved), timeout=10)
                updated = engine.catalog_queue.get(saved['id'])
                assert updated['full_assortment_verified'] is False
                if address_changed:
                    assert result['status'] != 'ok' and result['pages_read'] == 0
                    assert updated['status'] != 'complete' and updated['last_error']
                    assert cursor_position(updated['state'], following=True) == cursor_position(
                        saved['state'], following=True,
                    )
                    assert updated['state']['winelab_locator_only'] is True
                    assert updated['state']['store']['address'] == ''
                    assert updated['seen_ids'] == []
                else:
                    assert result['continuation']['pages_read'] == 1
                    assert updated['status'] == 'complete'
                    assert updated['state']['winelab_locator_only'] is False
                    assert updated['state']['store']['address']
                    assert updated['seen_ids'] == ['water']

        assert sorted(code for code, _ in api.sessions) == ['P0', 'P1', *targets]
        assert all(operations == ['details', 'form', 'select', 'verify_before', 'search', 'verify_after']
                   for _, operations in api.sessions)
        depth = {row['store']['id']: row for row in CatalogProgress(tmp_path).rows() if row['source'] == 'winelab'}
        verified = {'P0', 'P1'} if address_changed else set(api.coords)
        assert set(depth) == verified
        assert all(row['scope'] == 'search_results' and row['pages'] == 1 and row['unique_products_read'] == 1
                   and row['full_assortment_verified'] is False for row in depth.values())
        assert all(row['card_observations']['with_catalog_quantity'] == 1 for row in depth.values())
        prices = stored_prices(engine)
        assert len(prices) == len(verified)
        assert {identity: prices[identity] for identity in initial_prices} == initial_prices
        assert all(value == (next_stamp, 80) for identity, value in prices.items() if identity not in initial_prices)
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_winelab_queue_preserves_stock_independently_of_base_price(tmp_path, monkeypatch):
    fixture = NativeSessions(count=1)
    fixture.page_products = [
        [product(), dict(product(7), code='without-base', volumePrices=[])],
        [dict(product(0), code='preorder', isPreorder=True, maxQty=5, volumePrices=[]),
         dict(product(9), code='preorder-priced', isPreorder=True),
         dict(product(0), code='out', isPreorder=False),
         dict(product('8 bottles'), code='unverified-stock'),
         dict(product(4), code='blocked', disabled=True)],
    ]
    monkeypatch.setattr(WinelabNative,'default_client',staticmethod(fixture.client))
    clock = datetime.now(timezone.utc)
    first_stamp = (clock-timedelta(seconds=10)).isoformat()
    stamp = first_stamp
    monkeypatch.setattr('grocery.winelab.now', lambda:stamp)
    request = SearchRequest(query='вода',sources=['winelab'],per_source_limit=10)
    engine = Engine(tmp_path)
    try:
        await engine.search(request)
        saved, = engine.catalog_queue.rows()
        assert saved['status']=='pending' and saved['state']['next_offset']==2
        initial = stored_pass(tmp_path)
        assert set(initial['sku_prices'])=={'water'}
        exact = initial['sku_card_observations']
        assert exact['without-base']['catalog_quantity']==7 and exact['without-base']['observed_at']==first_stamp
        assert exact['without-base']['published_availability']=='in_stock'
    finally:
        await engine.transport.close()

    stamp = clock.isoformat()
    reopened = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(reopened.search)
    install(app,reopened,jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            response = (await client.post('/api/catalog-queue/continue',json={'queue_id':saved['id'],
                'expected_last_attempt':saved['last_attempt'],'max_pages':1,'max_requests':9})).raise_for_status().json()
            while response.get('status')=='running':
                response = (await client.get('/api/catalog-queue/jobs/'+response['job_id'])).raise_for_status().json()
            progress = (await client.get('/api/catalog-progress')).raise_for_status().json()
        assert fixture.sessions[-1]['pages']==[1,2]
        assert reopened.catalog_queue.get(saved['id'])['status']=='complete'
        current = stored_pass(tmp_path)
        evidence = current['sku_card_observations']
        assert all(evidence[key]==value for key,value in exact.items())
        assert current['sku_prices']['water']==initial['sku_prices']['water']
        assert evidence['preorder']['catalog_quantity']==0 and evidence['preorder']['preorder'] is True
        assert evidence['preorder']['published_availability']=='unknown' and 'preorder' not in current['sku_prices']
        assert evidence['preorder-priced']['catalog_quantity']==9 and evidence['preorder-priced']['preorder'] is True
        assert evidence['preorder-priced']['published_availability']=='unknown'
        assert evidence['out']['published_availability']=='out_of_stock'
        assert evidence['unverified-stock']['catalog_quantity'] is None
        assert evidence['blocked']['catalog_quantity']==4 and evidence['blocked']['order_blocked'] is True
        assert all(not card['physical_stock_verified'] for card in evidence.values())
        row, = progress['passes']
        stock = row['card_observations']
        assert row['scope']=='search_results' and not row['full_assortment_verified']
        assert stock['checked_for_availability']==7 and stock['with_catalog_quantity']==6
        assert stock['seller_in_stock']==2 and stock['seller_out_of_stock']==1
        assert stock['seller_preorder']==2 and stock['seller_order_blocked']==1
        published = reopened.get_search_catalog_prices(response['search_id'])['offers']
        offers = {item['id']:item for item in published}
        assert offers['preorder-priced']['availability']=='unknown' and offers['preorder-priced']['stock'] is None
        assert offers['preorder-priced']['price_rub']==80
        assert availability_observation(offers['preorder-priced'],as_of=clock)['state']=='unknown'
        assert offers['out']['availability']=='unavailable' and offers['out']['stock']==0
        assert offers['blocked']['availability']=='unavailable' and offers['blocked']['stock'] is None
        assert offers['unverified-stock']['availability']=='unknown' and offers['unverified-stock']['stock'] is None
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('photo_status', [200,403])
async def test_exact_winelab_keeps_title_without_price_and_checks_one_primary_photo(tmp_path,monkeypatch,photo_status):
    from grocery import server

    native = NativeSessions(count=1)
    point, = native.coords.values()
    native.coords = {'A001':point}
    native.photo_status = photo_status
    thumbnail = 'https://jmrkpxyvei.a.trbcdn.net/medias/1000001-96Wx96H?context=demo'
    main_photo = thumbnail.replace('96Wx96H','300Wx300H')
    images = [{'format':'thumbnail','imageType':'PRIMARY','url':thumbnail},
              {'format':'product','imageType':'PRIMARY','url':main_photo}]
    native.page_products = [[
        dict(product(),code='1000001',name='Вода 500 мл',url='/product/1000001',images=images),
        dict(product(),code='1000002',name='Вода 900 мл',url='/product/1000002',images=images,volumePrices=[]),
        dict(product(),code='1000003',name='Вода в ассортименте 250 мл',url='/product/1000003'),
    ]]
    monkeypatch.setattr(WinelabNative,'default_client',staticmethod(native.client))
    engine = Engine(tmp_path)
    jobs = SearchJobs(engine.search)
    monkeypatch.setattr(server,'engine',engine)
    monkeypatch.setattr(server,'jobs',jobs)
    report_app = FastAPI()
    install(report_app,engine,jobs)
    request = SearchRequest(query='вода',sources=['winelab'],winelab_store_id='A001',per_source_limit=10,
        max_requests=7,location={'address':'Москва, Амурская, дом A001, корпус 3',
                                 'latitude':point[0],'longitude':point[1],'radius_m':100})
    try:
        async with httpx.AsyncClient(base_url='http://testserver',transport=httpx.ASGITransport(app=server.app)) as api:
            result = (await api.post('/api/search-jobs/start',json=request.model_dump())).raise_for_status().json()
            assert result['request_budget']['used']==7
            search_id = result['search_id']
            detail = (await api.get(f'/api/search/{search_id}/product',params={
                'source':'winelab','offer_id':'1000001'})).raise_for_status().json()
            photo = detail['product']['metrics'].get('product_photo')
            if photo_status==200:
                assert photo['images']==[main_photo] and photo['verification']['state']=='working'
            else:
                assert photo is None
        async with httpx.AsyncClient(base_url='http://testserver',transport=httpx.ASGITransport(app=report_app)) as api:
            progress = (await api.get('/api/catalog-progress')).raise_for_status().json()
        assert native.photo_requests==[main_photo]
        raw = stored_pass(tmp_path)
        card = raw['sku_card_observations']['1000002']
        assert card['name']=='Вода 900 мл' and card['exact_variant'] is True
        assert '1000002' not in raw['sku_prices'] and 'photo_candidate' not in card
        row, = progress['passes']
        counts = row['catalog_field_coverage']
        assert counts['assortment']['total']==3 and not row['full_assortment_verified']
        assert counts['price']=={'confirmed':2,'total':3}
        assert counts['published_name']=={'confirmed':3,'total':3}
        assert counts['exact_name']=={'confirmed':2,'total':3}
        assert counts['published_photo_links']=={'confirmed':1,'total':3}
        assert counts['working_photo']=={'confirmed':int(photo_status==200),'total':3}
        assert counts['nutrition']['confirmed']==counts['complete_card']['confirmed']==0
    finally:
        await report_app.state.cursor_jobs.close()
        await report_app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_winelab_photo_queue_reuses_verified_images_and_pauses_only_media(tmp_path,monkeypatch):
    native = NativeSessions(count=1)
    point, = native.coords.values()
    native.coords = {'A001':point}
    codes = ('1000001','1000002','1000003')
    urls = {sku:f'https://jmrkpxyvei.a.trbcdn.net/medias/{sku}-300Wx300H?context=demo' for sku in codes}
    native.page_products = [[dict(product(),code=sku,name=f'Вода {i}00 мл',url=f'/product/{sku}',
                                   images=[{'format':'product','imageType':'PRIMARY','url':urls[sku]}])
                             for i,sku in enumerate(codes,1)]]
    monkeypatch.setattr(WinelabNative,'default_client',staticmethod(native.client))
    engine = Engine(tmp_path)
    await engine.transport.http.aclose()
    engine.transport.http = native.client()
    jobs = SearchJobs(engine.search)
    app = FastAPI()
    install(app,engine,jobs)
    initial = SearchRequest(query='вода',sources=['winelab'],winelab_store_id='A001',per_source_limit=10,
        max_requests=6,location={'address':'Москва, Амурская, дом A001, корпус 3',
                                 'latitude':point[0],'longitude':point[1],'radius_m':100})
    try:
        await engine.search(initial)
        before = stored_pass(tmp_path)
        assert not native.photo_requests
        row, = engine.catalog_queue.rows()
        body = {'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],
                'winelab_photo_limit':2,'max_requests':2,'budget_seconds':10}
        async with httpx.AsyncClient(base_url='http://testserver',transport=httpx.ASGITransport(app=app)) as api:
            async def audit(key, request=body):
                result = (await api.post('/api/catalog-queue/continue',json=request,
                                         headers={'Idempotency-Key':'winelab-audit-'+key})).raise_for_status().json()
                if result.get('status')=='running':
                    result = (await api.get('/api/catalog-queue/jobs/'+result['job_id'])).raise_for_status().json()
                return result

            done = await audit('photo-1')
            replay = await audit('photo-1')
            assert {k:v for k,v in replay.items() if k!='job_id'}==done
            assert done['request_budget']['used']==2
            assert done['field_audit']['photos_written']==2
            assert native.photo_requests==[urls[sku] for sku in codes[:2]]
            after = stored_pass(tmp_path)
            assert after['sku_prices']==before['sku_prices'] and after['last_observed_at']==before['last_observed_at']
            for sku in codes:
                fields = after['sku_card_observations'][sku]
                assert {k:v for k,v in fields.items() if k not in ('photo','photo_attempt')}==before['sku_card_observations'][sku]
            assert engine.catalog_queue.get(row['id'])==row

            native.photo_status = 403
            blocked = await audit('photo-2')
            assert blocked['status']=='backoff' and blocked['failure_scope']=='photo'
            assert blocked['http_status']==403 and native.photo_requests[-1]==urls[codes[-1]]
            paused = await audit('photo-3')
            assert paused['status']=='backoff' and len(native.photo_requests)==3
            assert engine.catalog_queue.source_retry_after('winelab_photos')==paused['retry_after']
            assert engine.catalog_queue.source_retry_after('winelab')==0

            native.page_products[0][0]['images'][0]['url'] = urls[codes[0]].replace('demo','new')
            budget = Budget(7)
            marker = current_budget.set(budget)
            try:
                search = await engine.search(initial.model_copy(update={'max_requests':7}))
            finally:
                current_budget.reset(marker)
            snapshot = engine._get_snapshot(search['search_id'])
            fresh, = snapshot.results
            assert fresh.status=='ok' and len(fresh.offers)==3 and budget.used==6
            assert len(native.photo_requests)==3
            # The search retains the completed cursor for this day. Exercise
            # the next accepted opening window with the fresh observations.
            cards = {card['retailer_article']:card for card in fresh.browser_evidence['stock_observations']}
            CatalogProgress(tmp_path).record('winelab',row['state']['store'],'direct','вода',list(codes),
                offset=0,total=3,complete=True,scope='search_results',sku_card_observations=cards)
            current = stored_pass(tmp_path)['sku_card_observations']
            assert 'photo' not in current[codes[0]]
            assert current[codes[1]]['photo']==after['sku_card_observations'][codes[1]]['photo']
            state = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes'][0]
            assert state['catalog_field_coverage']['working_photo']=={'confirmed':1,'total':3}
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_manual_winelab_continuation_keeps_other_branches_and_their_cursors(tmp_path, monkeypatch):
    api = WinelabAPI()
    monkeypatch.setattr(WinelabNative,'default_client',staticmethod(api.client))
    req = SearchRequest(query='вода',sources=['winelab'],per_source_limit=10,
        location={'source':'test','latitude':55.8,'longitude':37.75,'radius_m':200})
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    try:
        token = current_budget.set(Budget(14))
        try:
            response = await engine.search(req)
        finally:
            current_budget.reset(token)
        search_id = response['search_id']
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            for requested,remaining in [('P2',{'P3','P4'}),('P3',{'P4'})]:
                continued = await client.post(f'/api/search/{search_id}/continue',
                    json={'source':'winelab','store_id':requested,'max_pages':1})
                assert continued.raise_for_status().json()['continuation']['pages_read']==1
                available = await client.get(f'/api/search/{search_id}/continuations')
                assert {row['store']['id'] for row in available.raise_for_status().json()['pages']}==remaining
        result, = engine._get_snapshot(search_id).results
        assert {store.id for store in result.stores}=={'P0','P1','P2','P3'}
        assert {offer.store.id for offer in result.offers}=={'P0','P1','P2','P3'}
        assert {row['store_id'] for row in result.browser_evidence['branches']}==set(api.coords)
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()
