from copy import deepcopy
from types import SimpleNamespace
import pytest
from grocery.models import SearchRequest, Store
from tests.retail_requests import retail_search_request
from grocery.perekrestok import Perekrestok, parse_product, verify_selection, selected_store
from grocery.perekrestok_continuation import PerekrestokContinuation

STORE=Store(id='410',name='Перекрёсток',address='Москва, Измайловское шоссе д. 71 А',latitude=55.789558,longitude=37.752526)
SELECTION={'mode':'catalog','shop':{'id':410,'sapId':'2017','address':STORE.address}}
ROW={'title':'Добрый Cola без сахара, 1.5л','masterData':{'plu':'4274867','slug':'cola','unitName':'шт','quantum':1000},'priceTag':{'price':14499,'grossPrice':19499,'discountMinimumAmount':0},'balanceState':'many'}

def test_limited_reads_prioritize_missed_and_old_branches_before_recent_nearby():
    from grocery.perekrestok import prioritize_branches
    points=[{'id':i,'location':{'coordinates':[37.76,55.808+i*.001]}} for i in (1,2,3)]
    journal={'branches':{
        'perekrestok:1':{'last_attempt':{'state':'offers','observed_at':'2026-11-16T00:30:00Z'}},
        'perekrestok:2':{'last_attempt':{'state':'offers','observed_at':'2026-11-15T23:00:00Z'}},
        'perekrestok:3':{'last_attempt':{'state':'not_checked','observed_at':'2026-11-16T00:30:00Z'}}}}
    assert [r['id'] for r in prioritize_branches(points,SearchRequest(query='молоко'),journal)]==[3,2,1]

def test_only_retail_context_of_exact_branch_is_verified():
    assert verify_selection(SELECTION,STORE)=='2017'
    for key,value in [('mode','courier'),('shop',dict(SELECTION['shop'],id=411)),('shop',dict(SELECTION['shop'],address='Москва, другой дом'))]:
        wrong=deepcopy(SELECTION);wrong[key]=value
        with pytest.raises(ValueError):verify_selection(wrong,STORE)

def test_price_uses_ordinary_kopecks_and_label_volume():
    row=deepcopy(ROW);row['medianPrice']=1;row['priceTag']['unitPriceWithConditionalDiscount']=100
    offer=parse_product(row,STORE,'2026-11-15T00:00:00Z')
    assert offer.price_rub==144.99 and offer.amount==1500 and offer.amount_unit=='ml'
    assert offer.unit_price==96.66 and offer.store_context_verified
    row['priceTag']['discountMinimumAmount']=2
    assert parse_product(row,STORE,'now') is None



BANANAS = {
    'title': 'Бананы, 1 кг',
    'masterData': {'plu': '3757', 'slug': 'banany', 'unit': 2, 'unitName': 'кг',
                   'quantum': 500, 'quantumStep': 500, 'weight': None, 'volume': None},
    'priceTag': {'price': 15999, 'pricePerQuantum': None, 'grossPrice': None, 'grossPricePerQuantum': None,
                 'discountMinimumAmount': 0, 'discountCondition': None, 'unitPriceWithConditionalDiscount': 7999},
}


def test_weighted_price_uses_kg_rate_even_when_ordering_step_is_smaller():
    from grocery.discounts import checkout_prices
    from grocery.normalize import finalize_offer

    offer = parse_product(BANANAS, STORE, '2026-12-03T12:47:31Z')
    assert (offer.price_basis, offer.price_rub, offer.unit_price, offer.unit_price_unit) == ('kg', 159.99, 159.99, 'kg')
    assert offer.amount is None and finalize_offer(offer).amount is None
    assert checkout_prices(offer.model_dump(), 2)['total_rub'] is None
    assert offer.regular_price_rub is None and offer.nutrition.basis == 'unknown'
    assert offer.stock is None and offer.availability == 'unknown'


@pytest.mark.asyncio
async def test_bad_price_row_does_not_hide_weighted_offer_or_look_like_missing_sku():
    unknown_step = dict(BANANAS, priceTag=dict(BANANAS['priceTag'], pricePerQuantum=7999))
    unknown_terms = dict(ROW, priceTag=dict(ROW['priceTag'], discountMinimumAmount='не указано'))

    async def rpc(route, method='GET', body=None):
        if route == 'shop/points':
            return {'items': [{'id': 410, 'location': {'coordinates': [STORE.longitude, STORE.latitude]}}]}
        if route.startswith('delivery/'):
            return SELECTION
        return {'sapId': '2017', 'paginator': {'current': body['page'], 'nextPageExists': False},
                'items': [unknown_step, unknown_terms, BANANAS]}

    reader = Perekrestok(SimpleNamespace())
    reader.rpc = rpc
    reader.access_blocked = False
    request = retail_search_request(query='бананы')
    initial = await reader.read_catalog(request)
    offer, = initial.offers
    assert offer.catalog_product_id == '3757'
    branch, = initial.browser_evidence['branches']
    assert branch['price_rejection_counts'] == {'weighted_rate_unverified': 1, 'quantity_terms_unconfirmed': 1}

    continuation = PerekrestokContinuation(SimpleNamespace())
    continuation.rpc = rpc
    continuation.continuation_state = {'store': STORE.model_dump(), 'next_page': 1, 'sap_id': '2017'}
    page = await continuation.read_catalog(request)
    cursor, = page.browser_evidence['pagination']
    assert page.truncated and cursor['page_price_rejection_counts'] == branch['price_rejection_counts']
    assert [(item.catalog_product_id, item.price_basis) for item in page.offers] == [('3757', 'kg')]


@pytest.mark.asyncio
@pytest.mark.parametrize('ambiguous_page', [1, 2])
async def test_search_keeps_addressed_offers_without_advancing_ambiguous_pagination(ambiguous_page):
    reader = Perekrestok(SimpleNamespace())
    reader.access_blocked = False
    requested_pages = []

    async def rpc(route, method='GET', body=None):
        if route == 'shop/points':
            return {'items': [{'id': 410, 'location': {'coordinates': [STORE.longitude, STORE.latitude]}}]}
        if route == 'delivery/mode/pickup/410':
            return SELECTION
        page = body['page']
        requested_pages.append(page)
        pager = {'current': page}
        if page != ambiguous_page:
            pager['nextPageExists'] = True
        product = {**ROW, 'masterData': {**ROW['masterData'], 'plu': str(100 + page)}}
        return {'sapId': '2017', 'paginator': pager, 'items': [product]}

    reader.rpc = rpc
    result = await reader.read_catalog(retail_search_request(query='кола'))
    assert requested_pages == list(range(1, ambiguous_page + 1))
    assert [offer.catalog_product_id for offer in result.offers] == [str(100 + page) for page in requested_pages]
    assert all(offer.store_context_verified and offer.store.id == '410' for offer in result.offers)
    branch, = result.browser_evidence['branches']
    assert branch['pagination_error'] == 'pagination_unverified' and result.status == 'partial' and result.truncated
    assert branch['initial_search_counts']['rows_returned'] == ambiguous_page
    cursors = result.browser_evidence['pagination']
    if ambiguous_page == 1:
        assert cursors == []
    else:
        cursor, = cursors
        assert cursor['next_page'] == 2 and cursor['initial_processed_ids'] == ['101']


@pytest.mark.asyncio
@pytest.mark.parametrize('ambiguous_page', [1, 2])
@pytest.mark.parametrize('next_flag', [None, 'false', 0])
async def test_search_continuation_does_not_restart_or_complete_with_ambiguous_flag(ambiguous_page, next_flag):
    reader = PerekrestokContinuation(SimpleNamespace())
    reader.verify_boundary = True
    reader.continuation_state = {'store': STORE.model_dump(), 'sap_id': '2017', 'page': 1,
                                 'next_page': 2, 'product_ids': ['101']}
    requested_pages = []

    async def rpc(route, method='GET', body=None):
        if route == 'shop/points':
            return {'items': [{'id': 410, 'location': {'coordinates': [STORE.longitude, STORE.latitude]}}]}
        if route == 'delivery/mode/pickup/410':
            return SELECTION
        page = body['page']
        requested_pages.append(page)
        pager = {'current': page, 'nextPageExists': page == 1}
        if page == ambiguous_page:
            if next_flag is None:
                pager.pop('nextPageExists')
            else:
                pager['nextPageExists'] = next_flag
        product = {**ROW, 'masterData': {**ROW['masterData'], 'plu': str(100 + page)}}
        return {'sapId': '2017', 'paginator': pager, 'items': [product]}

    reader.rpc = rpc
    result = await reader.read_catalog(retail_search_request(query='кола'))
    assert requested_pages == list(range(1, ambiguous_page + 1))
    assert result.error_code == 'pagination_unverified' and result.truncated and not result.offers
    assert result.browser_evidence == {'failure_scope': 'branch'}


@pytest.mark.asyncio
@pytest.mark.parametrize('case',[None,'foreign_sap','foreign_sku','same_sku_unavailable'])
async def test_saved_recheck_requires_same_branch_and_sku(case):
    class Reader(Perekrestok):
        def __init__(self):pass
        async def rpc(self,route,method='GET',body=None):
            if route=='shop/points':
                return {'items':[{'id':410,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}]}
            if route=='delivery/mode/pickup/410':
                return SELECTION
            row=deepcopy(ROW)
            if case=='foreign_sku':row['masterData']['plu']='11111'
            if case=='same_sku_unavailable':row['balanceState']='none'
            return {'sapId':'OTHER' if case=='foreign_sap' else '2017',
                    'paginator':{'current':1},'items':[row]}
    old=parse_product(ROW,STORE,'2026-11-15T00:00:00Z')
    results={}
    await Reader().read_saved(SearchRequest(query='кола'), [(0,old)], results)
    current,status=results[0]
    if case in {'foreign_sap','foreign_sku'}:
        assert current is None
        assert status==('context_changed' if case=='foreign_sap' else 'sku_not_in_results')
    else:
        assert current.id==old.id and current.store.id==old.store.id
        assert current.availability==('unavailable' if case=='same_sku_unavailable' else 'confirmed')

@pytest.mark.asyncio
async def test_refresh_api_separates_stock_from_missing_price_and_requires_exact_variant(tmp_path, monkeypatch):
    from datetime import datetime
    import httpx
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs
    from grocery.models import SourceResult
    from grocery.shopping_api import install

    old = parse_product(ROW, STORE, '2026-11-15T00:00:00Z')
    row = {**ROW, 'priceTag': None, 'balanceState': 'none'}
    response_rows = [row]

    async def rpc(self, route, method='GET', body=None):
        if route == 'shop/points':
            return {'items': [{'id': 410, 'location': {'coordinates': [STORE.longitude, STORE.latitude]}}]}
        if route.startswith('delivery/'):
            return SELECTION
        return {'sapId': '2017', 'paginator': {'current': 1}, 'items': response_rows}

    async def without_worker(self, operation):
        return await operation()

    monkeypatch.setattr(Perekrestok, 'rpc', rpc)
    monkeypatch.setattr(Perekrestok, 'with_worker', without_worker)
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    request = SearchRequest(query='кола', sources=['perekrestok'])
    sid = engine._save_snapshot(request, [SourceResult(source='perekrestok', status='partial', offers=[old])])
    ref = {'source': 'perekrestok', 'offer_id': old.id, 'store_id': STORE.id, 'sales_channel': 'direct'}
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            capabilities = await client.get('/api/shopping-capabilities')
            assert capabilities.json()['selected_refresh']['perekrestok'] == 'exact_sku_selected_store_search'

            async def check():
                response = await client.post(f'/api/search/{sid}/refresh-selected', json={'items': [ref]})
                assert response.status_code == 200
                data = response.json()
                assert data['search_id'] is None
                return data['items'][0]

            missing = await check()
            assert missing['status'] == 'unavailable' and missing['observation']['state'] == 'unavailable'
            assert not missing['observation']['price_fresh'] and missing['price_change_rub'] is None
            current = missing['current']
            assert current['price_is_reference_only'] and current['observed_at'] == old.observed_at
            assert current['stock_evidence'] == 'perekrestok_retail_feed_balance_state' and current['stock'] is None
            assert datetime.fromisoformat(current['stock_observed_at']) > datetime.fromisoformat(old.observed_at)
            assert not missing['observation']['physical_stock_guaranteed']

            for level in ('many','few'):
                response_rows[:] = [{**row,'balanceState':level}]
                available = await check()
                assert available['status']=='availability_only'
                assert available['observation']['availability_observation']['state']=='available'
                assert not available['observation']['price_observation_fresh']
                assert available['current']['observed_at']==old.observed_at

            for rows, expected in (
                ([{**row, 'balanceState': None}], 'unconfirmed'),
                ([{**row, 'title': 'Добрый Cola без сахара, 2л'}], 'identity_changed'),
                ([row, row], 'unconfirmed'),
                ([], 'sku_not_in_results'),
            ):
                response_rows[:] = rows
                result = await check()
                assert result['status'] == expected and result['current'] is None
                assert result['observation']['availability_observation']['state'] == 'unknown'
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_wishlist_uses_other_retailer_while_magnit_is_paused(tmp_path,monkeypatch):
    from datetime import datetime, timedelta, timezone

    import httpx
    from fastapi import FastAPI
    from grocery.budget import consume
    from grocery.engine import Engine
    from grocery.models import Offer
    from grocery.wishlist import install, key_of

    now = datetime.now(timezone.utc)
    old_stamp = (now-timedelta(hours=30)).isoformat()
    saved = parse_product(ROW,STORE,old_stamp).model_dump()
    magnit = Offer(source='magnit',id='1010',name='Сыр контрольный 200 г',
        sales_channel='magnit_in_store',store=STORE,store_context_verified=True,amount=200,amount_unit='g',
        price_rub=90,observed_at=old_stamp,evidence_urls=[
            'https://magnit.ru/webgate/v2/goods/1010/stores/410?storetype=1&catalogtype=1']).model_dump()
    engine = Engine(tmp_path)
    engine.catalog_queue.pause_source('magnit',now.timestamp()+3600)
    app = FastAPI()
    jobs = install(app,engine)
    wishlist = app.state.wishlist
    token = wishlist.register('perekrestok-stock',[saved,magnit],'Проверка')
    wishlist.import_selection('perekrestok-stock',token,[key_of(saved),key_of(magnit)],1)
    calls = []

    async def rpc(self, route, method='GET', body=None):
        consume()
        calls.append(route)
        if route=='shop/points':
            return {'items':[{'id':410,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}]}
        if route=='delivery/mode/pickup/410':
            return SELECTION
        assert route=='catalog/product/feed' and body['filter']['textQuery']==saved['name']
        return {'sapId':'2017','paginator':{'current':1},'items':[{**ROW,'priceTag':None,'balanceState':'few'}]}

    async def without_worker(self, operation):
        return await operation()

    monkeypatch.setattr(Perekrestok,'rpc',rpc)
    monkeypatch.setattr(Perekrestok,'with_worker',without_worker)
    headers = {'Idempotency-Key':'fixture-perekrestok-due-stock'}
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            first = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            done = (await client.get('/api/wishlist/jobs/'+first['job_id'])).raise_for_status().json()
            replay = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            view = (await client.get('/api/wishlist')).raise_for_status().json()
            next_slot = (await client.post('/api/wishlist/refresh-due-prices',headers={
                'Idempotency-Key':'fixture-next-pause'})).raise_for_status().json()
    finally:
        await jobs.close()
        await engine.transport.close()
    assert first['job_id']==replay['job_id'] and next_slot['status']=='backoff'
    assert calls==['shop/points','delivery/mode/pickup/410','catalog/product/feed']
    assert done['request_budget']['used']==3
    assert done['check_summary']['availability_read']==1 and done['check_summary']['price_read']==0
    assert view['counts']['wishlist']==2
    item = next(row for row in view['items'] if row['key']==key_of(saved))
    observation = item['observation']
    assert observation['availability_observation']['state']=='available'
    assert observation['availability_observation']['observed_at']>old_stamp
    assert observation['price_observed_at']==old_stamp and not observation['price_observation_fresh']
    assert not observation['physical_stock_guaranteed']


@pytest.mark.asyncio
async def test_wrong_shop_in_feed_discards_prices():
    class Reader(Perekrestok):
        def __init__(self):self.access_blocked=False
        async def rpc(self,route,method='GET',body=None):
            if route=='shop/points':return {'items':[{'id':410,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}]}
            if route=='shop/410':return {'id':410,'address':STORE.address,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}
            if route.startswith('delivery/'):return SELECTION
            if route=='user/current':return SELECTION
            return {'sapId':'OTHER','paginator':{'current':1},'items':[ROW]}
    result=await Reader().read_catalog(retail_search_request(query='кола'))
    assert result.offers==[] and result.browser_evidence['branches'][0]['state']=='unavailable'
    assert 'initial_search_counts' not in result.browser_evidence['branches'][0]


@pytest.mark.asyncio
async def test_search_depth_counts_unique_skus_across_overlapping_pages():
    repeated = dict(ROW, primaryCategory={'id': 42})
    unpriced = dict(ROW, masterData=dict(ROW['masterData'], plu='unpriced'), priceTag={})

    class Reader(Perekrestok):
        def __init__(self):
            self.access_blocked = False

        async def rpc(self, route, method='GET', body=None):
            if route == 'shop/points':
                return {'items': [{'id': 410, 'location': {'coordinates': [STORE.longitude, STORE.latitude]}}]}
            if route == 'delivery/mode/pickup/410':
                return SELECTION
            page = body['page']
            return {
                'sapId': '2017',
                'paginator': {'current': page, 'nextPageExists': page == 1},
                'items': [ROW, {}] if page == 1 else [repeated, unpriced],
            }

    result = await Reader().read_catalog(retail_search_request(query='кола'))
    branch = result.browser_evidence['branches'][0]
    assert branch['rows_read'] == 4
    assert len(result.offers) == 1
    assert branch['initial_search_counts'] == {
        'scope': 'search_results',
        'rows_returned': 4,
        'unique_skus_returned': 2,
        'duplicate_sku_rows': 1,
        'rows_without_sku': 1,
        'observed_category_ids': ['42'],
        'skus_without_category': 1,
    }
    assert result.browser_evidence['pagination'][0]['sku_categories'] == {ROW['masterData']['plu']:['42'],'unpriced':[]}


@pytest.mark.asyncio
async def test_catalog_progress_preserves_observed_categories_across_perekrestok_pages(tmp_path, monkeypatch):
    import httpx
    from fastapi import FastAPI
    from grocery.catalog_progress import CatalogProgress
    from grocery.continuation import ContinueRequest, more
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    def product(sku, category=None, *, has_price=True):
        return {**ROW, 'masterData':{**ROW['masterData'],'plu':sku},
                'primaryCategory':{'id':category} if category is not None else {},
                'priceTag':ROW['priceTag'] if has_price else {}}

    pages = {1:[product('1',41),product('1',42),product('2')],
             2:[product('3',41),product('4',42,has_price=False)]}

    async def rpc(self, route, method='GET', body=None):
        if route == 'shop/points':
            return {'items':[{'id':410,'location':{'coordinates':[STORE.longitude, STORE.latitude]}}]}
        if route == 'delivery/mode/pickup/410':
            return SELECTION
        page = body['page']
        return {'sapId':'2017','paginator':{'current':page,'nextPageExists':page==1},'items':pages[page]}

    async def resume(self, req):
        return await PerekrestokContinuation.read_catalog(self, req)

    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    req = SearchRequest(query='кола',location={'latitude':STORE.latitude,'longitude':STORE.longitude})
    monkeypatch.setattr('grocery.perekrestok.MAX_CATALOG_REQUESTS',3)
    monkeypatch.setattr(Perekrestok,'rpc',rpc)
    monkeypatch.setattr(PerekrestokContinuation,'search',resume)
    try:
        reader = Perekrestok(engine.transport)
        reader.access_blocked = False
        first = await reader.read_catalog(req)
        sid = engine._save_snapshot(req,[first])
        initial, = CatalogProgress(tmp_path).rows()
        assert initial['unique_products_read'] == 2
        assert initial['sku_category_observations']['skus_in_multiple_categories'] == 1

        result = await more(engine,sid,ContinueRequest(source='perekrestok',store_id='410'))
        assert result['continuation']['pages_read'] == 1
        assert result['continuation']['cursor']['page_price_rejection_counts'] == {'ordinary_price_missing': 1}
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            response = await client.get('/api/catalog-progress')
        assert response.status_code == 200
        final, = response.json()['passes']
        assert final['unique_products_read'] == 4 and final['scope'] == 'search_results'
        assert final['categories'] == [
            {'category_id':'41','observed_unique_skus':2,'expected_skus':None},
            {'category_id':'42','observed_unique_skus':2,'expected_skus':None},
        ]
        assert final['sku_category_observations'] == {
            'skus_with_category':3,'skus_without_category_in_feed':1,'skus_without_category_record':0,
            'skus_in_multiple_categories':1,'category_tree_verified':False,
        }
        assert not final['full_assortment_verified']
        assert not any(o.catalog_product_id == '4' for o in engine._get_snapshot(sid).results[0].offers)
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('location_shift,has_next', [(0, False), (.002, False), (0, None)])
async def test_catalog_restarts_only_after_verified_page_order_changed(tmp_path, monkeypatch, location_shift, has_next):
    from grocery.continuation import ContinueRequest, more
    from grocery.engine import Engine
    from grocery.models import SourceResult

    engine = Engine(tmp_path)
    request = SearchRequest(query='кола', sources=['perekrestok'], per_source_limit=10)
    old = {'source': 'perekrestok', 'query': request.query, 'store': STORE.model_dump(),
           'sap_id': '2017', 'page': 1, 'next_page': 1, 'next_detail_offset': 1,
           'product_ids': ['old', 'other'], 'processed_product_ids': ['old']}
    row = engine.catalog_queue.record(request, old)
    pages = []
    feed = [dict(ROW, masterData=dict(ROW['masterData'], plu=str(i))) for i in range(24)]

    async def rpc(self, route, method='GET', body=None):
        if route == 'shop/points':
            return {'items': [{'id': 410, 'location': {'coordinates': [STORE.longitude + location_shift, STORE.latitude]}}]}
        if route.startswith('delivery/'):
            return SELECTION
        pages.append(body['page'])
        paginator = {'current': body['page']}
        if has_next is not None:
            paginator['nextPageExists'] = has_next
        return {'sapId': '2017', 'paginator': paginator, 'items': feed}

    async def use_one_worker(self, operation, *, ready_timeout):
        return await operation()

    monkeypatch.setattr(PerekrestokContinuation, 'rpc', rpc)
    monkeypatch.setattr(PerekrestokContinuation, 'with_worker', use_one_worker)
    try:
        sid = engine._save_snapshot(request, [SourceResult(source='perekrestok', status='partial',
                                    browser_evidence={'pagination': [old]})])
        res = await more(engine, sid, ContinueRequest(source='perekrestok', store_id=STORE.id,
                                                     max_pages=2, budget_seconds=30))
        saved = engine.catalog_queue.get(row['id'])
        if has_next is None:
            assert pages == [1] and res['status'] == 'pagination_unverified' and res['pages_read'] == 0
            assert saved['status'] == 'paused' and saved['state']['next_detail_offset'] == 1
            assert saved['seen_ids'] == ['old']
        elif location_shift:
            assert pages == [1]
            assert res['status'] == 'page_changed'
            assert saved['status'] == 'paused' and saved['state']['next_detail_offset'] == 1
        else:
            assert pages == [1, 1]
            assert res['continuation']['pages_read'] == 1
            assert saved['status'] == 'complete'
            assert set(saved['seen_ids']) == {entry['masterData']['plu'] for entry in feed}
    finally:
        await engine.transport.close()


def test_selector_binds_fresh_locator_identity_to_address_without_an_extra_shop_read():
    point={'id':410,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}
    selected=selected_store(SELECTION,point,SearchRequest(query='кола'))
    assert selected.id=='410' and selected.address==STORE.address
    with pytest.raises(ValueError):selected_store(SELECTION,dict(point,id=411),SearchRequest(query='кола'))
    with pytest.raises(ValueError):selected_store(dict(SELECTION,mode='courier'),point,SearchRequest(query='кола'))


@pytest.mark.asyncio
async def test_all_ten_branches_get_first_page_before_deeper_pages_with_bounded_requests():
    class Reader(Perekrestok):
        def __init__(self):self.access_blocked=False;self.calls=[];self.selected=None
        async def rpc(self,route,method='GET',body=None):
            self.calls.append((route,body))
            if route=='shop/points':
                return {'items':[{'id':i,'location':{'coordinates':[37.76,55.81]}}for i in range(1,11)]}
            if route.startswith('delivery/'):
                self.selected=int(route.rsplit('/',1)[1])
                return {'mode':'catalog','shop':{'id':self.selected,'sapId':str(self.selected),'address':'Москва, дом '+str(self.selected)}}
            assert route=='catalog/product/feed'  # No redundant shop/user calls.
            return {'sapId':str(self.selected),'paginator':{'current':body['page'],'nextPageExists':True},'items':[ROW]}
    reader=Reader();result=await reader.read_catalog(retail_search_request(query='кола'))
    assert {o.store.id for o in result.offers}=={str(i)for i in range(1,11)}
    pages=[body['page']for route,body in reader.calls if route=='catalog/product/feed']
    assert pages[:10]==[1]*10
    assert len(reader.calls)<=25 and result.truncated
    assert all(b['state']=='offers' for b in result.browser_evidence['branches'])

@pytest.mark.asyncio
async def test_excluded_eda_preserves_direct_blocker_and_worker_serialization():
    from grocery.eda import MultiCatalog
    from grocery.models import SourceResult
    class Direct:
        background_http=False
        async def search(self,req):return SourceResult(source='perekrestok',status='network_blocked',message='Проверка доступа',stores=[STORE])
    class Eda:
        async def search(self,req):pytest.fail('Excluded Yandex Eda must never run')
    combined=MultiCatalog('perekrestok',Direct(),Eda())
    assert combined.background_http is False
    result=await combined.search(SearchRequest(query='кола'))
    assert result.status=='network_blocked' and result.message=='Проверка доступа' and result.stores==[STORE]


@pytest.mark.asyncio
async def test_mixed_channels_keep_direct_prices_and_each_channels_failed_branch():
    from grocery.eda import MultiCatalog
    from grocery.models import SourceResult
    offer=parse_product(ROW,STORE,'2026-11-15T10:00:00Z')
    class Direct:
        name='Перекрёсток'
        async def search(self,req):return SourceResult(source='perekrestok',status='partial',offers=[offer],truncated=True,
            browser_evidence={'branches':[dict(store_id='410',state='offers'),dict(store_id='411',state='unavailable')]})
    class Backup:
        async def search(self,req):return SourceResult(source='perekrestok',status='partial',offers=[offer.model_copy(update={'sales_channel':'edadeal'})],
            browser_evidence={'branches':[dict(store_id='411',state='offers')]})
    result=await MultiCatalog('perekrestok',Direct(),None,Backup()).search(SearchRequest(query='кола'))
    assert 'Прямые цены' in result.message and 'Едадила' in result.message
    assert {o.sales_channel for o in result.offers}=={'direct','edadeal'}
    direct=result.browser_evidence['channel_results'][0]
    assert direct['truncated'] and direct['branches'][1]['state']=='unavailable'


# C04: isolated native taxonomy metadata; fixture assertions make no live requests.
import json
from pathlib import Path
from grocery import perekrestok_catalog as catalog
from grocery.budget import consume, current_budget
from grocery.models import SourceResult
from grocery.perekrestok_routes import allowed_route


CATALOG_TREE_FIXTURE = json.loads((Path(__file__).parent / "fixtures/perekrestok-catalog-tree.json").read_text())
CATALOG_TREE_ADDRESS = "Москва, Измайловское шоссе д. 71 А"
CATALOG_TREE_CONTEXT = {"mode": "catalog", "shop": {"id": 410, "sapId": "2017", "address": CATALOG_TREE_ADDRESS}}


class CatalogTreeReader:
    def __init__(self, tree=None):
        self.tree = deepcopy(CATALOG_TREE_FIXTURE if tree is None else tree)
        self.calls = []
        self.before = deepcopy(CATALOG_TREE_CONTEXT)
        self.after = deepcopy(CATALOG_TREE_CONTEXT)

    async def rpc(self, route, method="GET", body=None):
        consume()
        self.calls.append((route, method, body))
        if route == "shop/points":
            return {"items": [{"id": 410, "location": {"coordinates": [37.752526, 55.789558]}}]}
        if route == "delivery/mode/pickup/410":
            return deepcopy(CATALOG_TREE_CONTEXT)
        if route == "user/current":
            return deepcopy(self.after if any(call[0] == "catalog" for call in self.calls) else self.before)
        assert route == "catalog" and method == "GET" and body is None
        return self.tree


@pytest.mark.asyncio
async def test_c04_selected_session_alone_does_not_make_a_tree_branch_specific():
    reader = CatalogTreeReader()
    reader.tree.update(token="private-fixture-sentinel", headers={"auth": "private-fixture-sentinel"})
    reader.tree["items"][0]["category"]["auth"] = "private-fixture-sentinel"
    result = await catalog.read_catalog_tree(reader, "410")
    assert result["status"] == "observed" and result["scope"] == "general_catalog_tree"
    assert result["selected_store_verified"] and not result["tree_branch_verified"]
    assert result["selected_store"]["id"] == "410" and result["selected_store"]["address"] == CATALOG_TREE_ADDRESS
    assert result["selected_sap_id"] == "2017"
    assert not result["full_category_tree_verified"] and not result["category_product_counts_verified"]
    assert not result["full_assortment_verified"]
    assert result["tree"]["items"][0]["children"][0]["category"] == {"id": 373, "title": "Творог", "parentId": 12}
    assert "private-fixture-sentinel" not in json.dumps(result)
    assert [call[:2] for call in reader.calls] == [
        ("shop/points", "GET"), ("delivery/mode/pickup/410", "PUT"),
        ("user/current", "GET"), ("catalog", "GET"), ("user/current", "GET")]


@pytest.mark.asyncio
async def test_c04_explicit_matching_response_sap_binds_tree_but_does_not_prove_completeness():
    result = await catalog.read_catalog_tree(CatalogTreeReader(CATALOG_TREE_FIXTURE | {"sapId": "2017"}), "410")
    assert result["scope"] == "selected_store_catalog_tree" and result["tree_branch_verified"]
    assert not result["full_category_tree_verified"] and not result["full_assortment_verified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"sapId": "OTHER"}, {"shopId": 998},
                                   {"shop": {"id": 410, "sapId": "OTHER"}}])
async def test_c04_explicit_other_catalog_context_is_rejected(extra):
    with pytest.raises(ValueError, match="catalog_tree_(sap|store)_changed"):
        await catalog.read_catalog_tree(CatalogTreeReader(CATALOG_TREE_FIXTURE | extra), "410")


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "after"])
async def test_c04_native_selection_must_match_before_and_after_catalog(when):
    reader = CatalogTreeReader()
    getattr(reader, when)["shop"]["sapId"] = "OTHER"
    with pytest.raises(ValueError, match="Selected retail branch mismatch"):
        await catalog.read_catalog_tree(reader, "410")
    assert any(call[0] == "catalog" for call in reader.calls) is (when == "after")


@pytest.mark.asyncio
async def test_c04_unknown_response_shape_cannot_be_called_a_category_tree():
    result = await catalog.read_catalog_tree(CatalogTreeReader({"sapId": "2017", "unrecognized": []}), "410")
    assert result["status"] == "partial" and result["error_code"] == "catalog_tree_schema_unverified"
    assert result["selected_store_verified"] and not result["tree_branch_verified"]
    assert result["tree"] is None


def test_c04_worker_adds_only_bodyless_get_catalog_to_existing_permissions():
    assert allowed_route("catalog")
    assert allowed_route("catalog/category/feed/117")
    assert allowed_route("shop/points") and allowed_route("user/current")
    assert allowed_route("delivery/mode/pickup/410", "PUT")
    assert allowed_route("catalog/product/feed", "POST", {})
    for route, method, body in [("catalog", "POST", {}), ("catalog", "GET", {}), ("catalog/", "GET", None),
                                ("catalog/tree", "POST", {}), ("catalog/category/373/full", "GET", None),
                                ("https://example.com/catalog", "GET", None), ("catalog?shopId=410", "GET", None),
                                ("catalog/category/feed/117", "GET", {}), ("catalog/category/feed/117?shopId=410", "GET", None)]:
        assert not allowed_route(route, method, body)


@pytest.mark.asyncio
async def test_c04_excluded_source_does_not_start_native_requests(monkeypatch):
    monkeypatch.setattr(catalog, "sales_scope_allowed", lambda *args: False)
    reader = CatalogTreeReader()
    assert (await catalog.read_catalog_tree(reader, "410"))["status"] == "disabled"
    assert reader.calls == []
    assert (await catalog.inspect_catalog(SimpleNamespace(), "410"))["status"] == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [4, 6])
async def test_c04_local_inspection_reuses_worker_and_request_budget_and_closes_it(tmp_path, monkeypatch, limit):
    instances = []
    class Worker(CatalogTreeReader):
        def __init__(self, transport):
            super().__init__()
            self.closed = False
            instances.append(self)

        async def with_worker(self, operation, *, ready_timeout):
            assert ready_timeout == 45
            return await operation()

        async def close(self):
            self.closed = True

    monkeypatch.setattr(catalog, "Perekrestok", Worker)
    result = await catalog.inspect_catalog(SimpleNamespace(runtime=tmp_path), "410", max_requests=limit)
    assert result["status"] == ("partial" if limit == 4 else "observed")
    assert result.get("error_code") == ("request_budget" if limit == 4 else None)
    assert result["request_budget"] == {"limit": limit, "used": min(5, limit)}
    assert instances[0].closed and current_budget.get() is None
    if limit == 4:
        assert "tree" not in result  # A missed after-readback cannot publish the tree.


@pytest.mark.asyncio
async def test_c04_normal_worker_block_or_cooldown_does_not_start_an_alternative_reader(tmp_path, monkeypatch):
    class Blocked:
        def __init__(self, transport):
            pass

        async def with_worker(self, operation, **kwargs):
            return SourceResult(source="perekrestok", status="network_blocked", error_code="cooldown",
                                browser_evidence={"failure_scope": "source", "http_status": 403,
                                                  "headers": {"auth": "private-fixture-sentinel"}})

        async def close(self):
            pass
    monkeypatch.setattr(catalog, "Perekrestok", Blocked)
    result = await catalog.inspect_catalog(SimpleNamespace(runtime=tmp_path), "410")
    assert result["status"] == "network_blocked" and result["error_code"] == "cooldown"
    assert result["failure_scope"] == "source" and result["http_status"] == 403
    assert "private-fixture-sentinel" not in json.dumps(result)
    assert result["request_budget"]["used"] == 0 and "tree" not in result


def test_c04_worker_runtime_argument_keeps_old_default_without_copying_sessions(tmp_path):
    from grocery.perekrestok_routes import worker_runtime
    default = tmp_path / "checkout" / ".runtime"
    actual = tmp_path / "service" / ".runtime"
    assert worker_runtime(["worker.py", "browser"], default) == default
    assert worker_runtime(["worker.py", "browser", str(actual)], default) == actual.resolve()


def test_observed_bootstrap_version_accepts_only_official_customer_prefix():
    from grocery.perekrestok_routes import customer_api_version

    assert customer_api_version('https://www.perekrestok.ru/api/customer/1.4.1.0/catalog?x=1.5.0') == '1.4.1.0'
    assert customer_api_version('https://www.perekrestok.ru/api/customer/1.5/catalog') == '1.5'
    for url in ('https://www.perekrestok.ru.example.test/api/customer/1.5/catalog',
                'https://www.perekrestok.ru/api/customer/other/catalog',
                'https://www.perekrestok.ru/else?url=/api/customer/1.5/catalog'):
        assert customer_api_version(url) is None


@pytest.mark.asyncio
async def test_c04_native_launcher_passes_the_same_runtime_to_worker(tmp_path, monkeypatch):
    from grocery.perekrestok import Perekrestok
    (tmp_path / "background-x5.json").write_text(json.dumps({"enabled": True, "python": "fixture-python", "browser": "fixture-browser"}))
    launched = []
    async def spawn(*args, **kwargs):
        launched.append(args)
        return SimpleNamespace()
    reader = Perekrestok(SimpleNamespace(runtime=tmp_path))
    async def receive(timeout):
        return {"ready": True}
    async def close():
        pass
    async def operation():
        return {"status": "fixture"}
    monkeypatch.setattr("grocery.perekrestok.asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr(reader, "receive", receive)
    monkeypatch.setattr(reader, "close", close)
    assert await reader._run_worker(operation, ready_timeout=45) == {"status": "fixture"}
    assert launched[0][0] == "fixture-python" and launched[0][2] == "fixture-browser"
    assert launched[0][3] == str(tmp_path.resolve())


@pytest.mark.asyncio
async def test_c04_selected_branch_mismatch_is_not_reported_as_a_source_denial(tmp_path, monkeypatch):
    class Changed(CatalogTreeReader):
        def __init__(self, transport):
            super().__init__()
            self.after["shop"]["id"] = 998
        async def with_worker(self, operation, **kwargs):
            return await operation()
        async def close(self):
            pass
    monkeypatch.setattr(catalog, "Perekrestok", Changed)
    result = await catalog.inspect_catalog(SimpleNamespace(runtime=tmp_path), "410")
    assert result["error_code"] == "context_unverified" and result["failure_scope"] == "branch"
    assert "http_status" not in result and "tree" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("data,expected", [
    ({"unknownShape": {"token": "private-fixture-sentinel"}, "count": 0, "flag": False,
      "empty": None, "rows": [], "secret-value-with-dashes": "private-fixture-sentinel"},
     {"root_type": "object", "fields": {"unknownShape": "object", "count": "number", "flag": "boolean",
                                          "empty": "null", "rows": "array"}, "fields_truncated": False}),
    (None, {"root_type": "null"}),
    ("private-fixture-sentinel", {"root_type": "string"}),
])
async def test_c04_unknown_schema_keeps_only_bounded_field_names_and_types(data, expected):
    reader = CatalogTreeReader()
    reader.tree = data
    result = await catalog.read_catalog_tree(reader, "410")
    assert result["response_shape"] == expected
    assert result["status"] == "partial" and result["tree"] is None
    assert "private-fixture-sentinel" not in json.dumps(result)


@pytest.mark.asyncio
async def test_c04_native_array_tree_is_general_and_never_implicitly_bound_to_store():
    result = await catalog.read_catalog_tree(CatalogTreeReader(CATALOG_TREE_FIXTURE["items"]), "410")
    assert result["response_shape"] == {"root_type": "array"}
    assert result["scope"] == "general_catalog_tree" and not result["tree_branch_verified"]
    assert result["tree"][0]["category"]["id"] == 12


def test_c04_response_shape_is_limited_and_does_not_export_values():
    data = {"field_" + str(i): "private-fixture-sentinel" for i in range(100)}
    summary = catalog.response_shape(data)
    assert len(summary["fields"]) == 64 and summary["fields_truncated"]
    assert "private-fixture-sentinel" not in json.dumps(summary)


@pytest.mark.asyncio
async def test_c04_metadata_does_not_weaken_existing_object_rpc_contract(monkeypatch):
    from grocery.perekrestok import Perekrestok
    reader = Perekrestok(SimpleNamespace())
    class Input:
        def write(self, data):
            pass
        async def drain(self):
            pass
    reader.process = SimpleNamespace(stdin=Input())
    async def receive(timeout):
        return {"status": 200, "data": {"content": []}}
    async def no_wait(*args):
        pass
    monkeypatch.setattr(reader, "receive", receive)
    monkeypatch.setattr("grocery.perekrestok.asyncio.sleep", no_wait)
    with pytest.raises(ValueError, match="Invalid catalog response"):
        await reader.rpc("catalog")
    with pytest.raises(ValueError, match="Invalid catalog response"):
        await reader.rpc("shop/points")
    with pytest.raises(ValueError, match="Invalid catalog response"):
        await reader.rpc("catalog/product/feed", "POST", {})

    from grocery.transport import NetworkBlocked
    async def missing(timeout):
        return {"status": 404, "data": None}
    monkeypatch.setattr(reader, "receive", missing)
    with pytest.raises(NetworkBlocked, match="HTTP 404"):
        await reader.rpc("catalog/category/feed/117")
    assert reader.access_http_status == 404 and reader.access_scope == "branch"
    assert not reader.access_blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("second_sap,second_sku", [("2017", 123), ("2017", 124), ("OTHER", 124)])
async def test_c04_category_feed_keeps_sku_scope_and_requires_matching_branch(second_sap, second_sku):
    class Reader(CatalogTreeReader):
        async def rpc(self, route, method="GET", body=None):
            if route != "catalog/product/feed":
                return await super().rpc(route, method, body)
            self.calls.append((route, method, body))
            number = body["page"]
            return {"sapId": "2017" if number == 1 else second_sap, "categoryId": 117,
                    "paginator": {"current": number, "nextPageExists": number == 1, "totalItems": 2},
                    "items": [{"masterData": {"plu": 123 if number == 1 else second_sku, "slug": "tvorog",
                                              "unitName": "шт", "quantum": 1000},
                               "priceTag": {"price": 4999}, "title": "Творог 125 г",
                               "primaryCategory": {"id": 373}, "balanceState": "few",
                               "personal": "hidden-fixture-value"}]}

    reader = Reader()
    result = await catalog.read_category_products(reader, "410", "117", max_pages=2)
    if second_sap == "OTHER":
        assert result["status"] == "partial" and result["failed_page"]["page"] == 2
        assert len(result["pages"]) == 1 and result["pages"][0]["sku_rows"] == ["123"]
        assert not result["end_of_feed_reported"] and reader.calls[-1][0] == "user/current"
        assert catalog.saved_category_boundary(result,"410",117) == (1,["123"],{"123"})
        return
    calls = [body for route, method, body in reader.calls if route == "catalog/product/feed" and method == "POST"]
    assert calls == [{"filter": {"category": 117}, "page": number, "perPage": 48,
                      "withBestProductReviews": False} for number in ((1, 2) if second_sku == 123 else (1, 2, 1))]
    assert (reader.calls[-1][0], result["request_filter"]) == ("user/current", {"category": 117})
    assert result["pages"][0]["sku_categories"] == {"123": ["373"]}
    assert result["pages"][0]["offers"][0]["price_rub"] == 49.99
    assert result["pages"][0]["paginator"]["totalItems"] == 2
    assert result["unique_skus_returned"] == len({123, second_sku})
    assert result["pages"][1]["overlap_with_previous_pages"] == int(second_sku == 123)
    assert not result["category_product_counts_verified"] and not result["full_assortment_verified"]
    assert "hidden-fixture-value" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("anchor_sku,third_sku", [("302","303"),("changed","303"),("302","301")])
async def test_c04_category_continuation_verifies_same_page_before_reading_tail(anchor_sku,third_sku):
    class Reader(CatalogTreeReader):
        async def rpc(self, route, method="GET", body=None):
            if route != "catalog/product/feed":
                return await super().rpc(route, method, body)
            self.calls.append((route, method, body))
            number = body["page"]
            sku = "301" if number == 1 else anchor_sku if number == 2 else third_sku
            return {"sapId": "2017", "paginator": {"current": number, "nextPageExists": number in (1, 2)},
                    "items": [{"masterData": {"plu": sku}}]}

    previous = {"source": "perekrestok", "scope": "selected_store_category_feed", "status": "observed",
                "selected_store_verified": True, "selected_store": {"id": "410", "address": CATALOG_TREE_ADDRESS},
                "selected_sap_id": "2017", "request_filter": {"category": 117},
                "pages": [{"page": 1, "paginator": {"current": 1, "nextPageExists": True},
                           "sku_rows": ["301"], "overlap_with_previous_pages": 0},
                          {"page": 2, "paginator": {"current": 2, "nextPageExists": True},
                           "sku_rows": ["302"], "overlap_with_previous_pages": 0}]}
    previous["category_head"] = catalog.category_head("410","2017",117,["301"],"2026-12-03T15:00:00Z")
    reader = Reader()
    result = await catalog.read_category_products(reader, "410", "117", max_pages=1, previous=previous)
    pages = [body["page"] for route, _, body in reader.calls if route == "catalog/product/feed"]
    assert result["checked_boundary_page"] == 2 and not result["full_assortment_verified"]
    if anchor_sku == "302":
        assert pages == ([2,3] if third_sku == "301" else [2,3,1]) and result["end_of_feed_reported"]
        assert result["prior_sku_ids"] == ["301","302"]
        assert result["unique_skus_returned"] == 1 and result["pages"][0]["sku_rows"] == [third_sku]
        if third_sku == "301":
            assert result["status"] == "partial" and result["error_code"] == "category_page_overlap"
            assert result["pages"][0]["overlap_with_previous_pages"] == 1
    else:
        assert pages == [2] and result["error_code"] == "category_page_changed"


@pytest.mark.asyncio
async def test_c04_widget_group_count_is_not_the_length_of_the_product_preview():
    class Reader(CatalogTreeReader):
        async def rpc(self, route, method="GET", body=None):
            if route != "catalog/category/feed/117":
                return await super().rpc(route, method, body)
            assert method == "GET" and body is None
            return {"category": {"id": 117, "title": "Творог", "catalogs": [1,2]},
                    "items": [{"category": {"id": 117, "title": "Творог"},
                               "count": 75, "products": [{"masterData": {"plu": 625}}]}]}

    result = await catalog.read_category_summary(Reader(), "410", "117")
    assert result["groups"] == [{"category_id": "117", "title": "Творог", "publisher_count": 75,
                                 "preview_sku_rows": ["625"]}]
    assert result["catalog_ids"] == ["1","2"]
    assert result["scope"] == "general_category_widgets" and not result["category_branch_verified"]
    assert not result["category_product_counts_verified"] and not result["full_assortment_verified"]


def test_category_records_stock_and_raw_terms_when_a_price_is_unconfirmed():
    from collections import Counter

    row = deepcopy(ROW)
    row["balanceState"] = "none"
    row["catalogPrimaryCategory"] = {"id": 117}
    row["priceTag"].update(discountMinimumAmount=2, unitPriceWithConditionalDiscount=9999,
                           discountCondition={"code": "private-fixture-sentinel"},
                           labels=[{"text": " При покупке от 2 кг ", "code": "private-fixture-sentinel"},
                                   {"text": "а" * 161}, {"text": {"secret": "private-fixture-sentinel"}}])
    stamp = "2026-12-03T15:22:30Z"
    rejections = Counter()
    offers, observations = catalog.category_product_evidence([row], ["4274867"], STORE, stamp, rejections)
    assert offers == [] and rejections == {"quantity_terms_unconfirmed": 1}
    assert observations == [{
        "sku": "4274867", "availability": "unavailable", "stock_observed_at": stamp,
        "name": catalog.clean(row["title"]),
        "stock_evidence": "perekrestok_retail_feed_balance_state", "catalog_primary_category_id": "117",
        "price_rejection": "quantity_terms_unconfirmed",
        "source_price_fields": {"price": 14499, "grossPrice": 19499, "discountMinimumAmount": 2,
                                "unitPriceWithConditionalDiscount": 9999},
        "source_price_label_texts": ["При покупке от 2 кг"],
        "discount_condition_shape": {"root_type": "object", "fields": {"code": "string"}, "fields_truncated": False},
        "source_quantity_condition": {},
    }]


@pytest.mark.parametrize("changes", [None, {"minQuantity": 3}, {"discountPercent": 15},
                                     {"basePriceType": "loyaltyPrice"}, {"requiresCard": True}])
def test_perekrestok_distinguishes_single_price_from_verified_quantity_terms(changes):
    from grocery.discounts import apply_quantity_promotion, checkout_prices

    row = deepcopy(ROW)
    row["priceTag"] = {"price": 5199, "grossPrice": None, "discountMinimumAmount": 2000,
                       "pricePerQuantum": None, "grossPricePerQuantum": None,
                       "unitPriceWithConditionalDiscount": 4523,
                       "discountCondition": {"basePriceType": "price", "minQuantity": 2,
                                             "discountPercent": 13, "finalUnitPrice": 4523}}
    if changes:
        row["priceTag"]["discountCondition"].update(changes)
    offer = parse_product(row,STORE,"2026-12-03T15:40:00Z")
    if changes:
        assert offer is None
        return
    assert offer.price_rub == 51.99 and offer.quantity_promotion.price_rub == 45.23
    assert offer.quantity_promotion.minimum_quantity == 2
    assert checkout_prices(offer.model_dump(),1)["unit_rub"] == 51.99
    assert checkout_prices(offer.model_dump(),2)["total_rub"] == 90.46
    for quantity, price in ((1,51.99),(2,45.23)):
        assert apply_quantity_promotion(offer,SearchRequest(query="творог",quantity=quantity)).price_rub == price


# E06: synthetic detail with an explicit basis and an unconfirmed fiber value.
DETAIL_TITLE = "Творог 5% Молочный знак, 180г"
DETAIL_FIXTURE = {
    "id": 12345, "plu": "4216657", "title": DETAIL_TITLE,
    "masterData": {"plu": "4216657", "unit": 1, "unitName": "шт", "quantum": 1000,
                   "weight": 180, "volume": None},
    "labelCharacteristics": [{"title": "На 100 г", "items": [
        {"title": "Белки", "value": 16, "unit": "г"},
        {"title": "Клетчатка", "value": 0, "unit": "г", "customerName": "private-fixture-sentinel"}]}],
    "mainCharacteristics": [], "features": [{"title": "Пищевая ценность на 100 г",
        "items": [{"title": "Белки", "displayValues": ["16 г"]}]}],
    "buyer": {"name": "private-fixture-sentinel"}, "token": "private-fixture-sentinel",
    "priceTag": {"price": 1}, "balanceState": "enough",
}


class ProductDetailReader(CatalogTreeReader):
    def __init__(self, data=None):
        super().__init__()
        self.detail = deepcopy(DETAIL_FIXTURE if data is None else data)

    async def rpc(self, route, method="GET", body=None):
        if route == "catalog/product/plu4216657":
            assert method == "GET" and body is None
            consume()
            self.calls.append((route, method, body))
            return self.detail
        if route == "user/current":
            consume()
            self.calls.append((route, method, body))
            after = any(call[0] == "catalog/product/plu4216657" for call in self.calls)
            return deepcopy(self.after if after else self.before)
        return await super().rpc(route, method, body)


def test_e06_displayed_label_controls_basis_and_zeros():
    from grocery.perekrestok import product_nutrition

    data = deepcopy(DETAIL_FIXTURE)
    data["masterData"]["slug"] = "tvorog"
    data["features"] = [{"title": "Пищевая ценность на 100мл", "items": [
        {"title": "Ккал", "displayValues": ["95.0"], "values": ["95000"]},
        {"title": "Белки", "displayValues": ["8,6 г"]},
        {"title": "Жиры", "displayValues": ["5.0 г"]},
        {"title": "Углеводы", "displayValues": ["0 г"]},
        {"title": "Клетчатка", "displayValues": ["1.0 мг"]},
    ]}]
    nutrition = product_nutrition(data)
    assert (nutrition.basis, nutrition.kcal, nutrition.protein, nutrition.fat, nutrition.carbs) == (
        "100ml", 95, 8.6, 5, 0,
    )
    assert nutrition.fiber is None
    offer = parse_product(data,STORE,"2026-12-03T15:00:00Z")
    assert (offer.amount,offer.amount_unit,offer.nutrition.basis)==(180,"g","100ml")
    assert offer.metrics["nutrition_observation"]["observed_at"] == "2026-12-03T15:00:00Z"
    series = data["features"][0]
    series["items"].append({"title":"Белки","displayValues":["16 г"]})
    assert product_nutrition(data).basis == "unknown"
    series["items"].pop()
    series["title"] = "Пищевая ценность"
    assert product_nutrition(data).basis == "unknown"


@pytest.mark.asyncio
async def test_e06_exact_plu_and_variant_are_distinct_from_response_branch_and_nutrition():
    reader = ProductDetailReader()
    result = await catalog.read_product_detail(reader, "410", "4216657", DETAIL_TITLE)
    assert result["status"] == "observed" and result["sku"] == "4216657"
    assert result["product_identity_verified"] and result["variant_verified"]
    assert result["selected_store_verified"] and not result["detail_branch_verified"]
    assert result["selected_sap_id"] == "2017" and result["scope"] == "general_product_detail"
    assert result["nutrition_verified"] and result["nutrition_basis"] == "100g"
    assert result["nutrition"]["protein"] == 16 and "fiber" not in result["nutrition"]
    assert not result["nutrition_complete"]
    assert result["package"] == {"amount": 180, "unit": "g", "basis": "exact_title"}
    assert result["source_units"] == {"unit": 1, "unitName": "шт", "quantum": 1000, "weight": 180}
    assert result["label_fields"]["labelCharacteristics"][0]["items"][1]["value"] == 0
    assert result["label_fields"]["features"][0]["items"][0]["displayValues"] == ["16 г"]
    assert "private-fixture-sentinel" not in json.dumps(result) and "priceTag" not in result
    assert [call[:2] for call in reader.calls] == [
        ("shop/points", "GET"), ("delivery/mode/pickup/410", "PUT"), ("user/current", "GET"),
        ("catalog/product/plu4216657", "GET"), ("user/current", "GET")]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,error", [
    ({"id": 4216657, "masterData": {"plu": "4274201"}}, "product_identity_unverified"),
    ({"plu": "4274201"}, "product_identity_unverified"),
    ({"title": "Творог 5% Молочный знак, 170г"}, "product_variant_unverified"),
    ({"title": "Творог 5% Молочный знак, 180мл"}, "product_variant_unverified"),
])
async def test_e06_other_sku_or_package_cannot_publish_label_values(changes, error):
    reader = ProductDetailReader(DETAIL_FIXTURE | changes)
    result = await catalog.read_product_detail(reader, "410", "4216657", DETAIL_TITLE)
    assert result["error_code"] == error and result["status"] == "partial"
    assert not result["variant_verified"] and "label_fields" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "after", "response"])
async def test_e06_wrong_branch_sap_cannot_publish_detail(when):
    reader = ProductDetailReader()
    if when == "response":
        reader.detail["sapId"] = "OTHER"
    else:
        getattr(reader, when)["shop"]["sapId"] = "OTHER"
    with pytest.raises(ValueError):
        await catalog.read_product_detail(reader, "410", "4216657", DETAIL_TITLE)
    assert sum(call[0] == "catalog/product/plu4216657" for call in reader.calls) == (when != "before")


@pytest.mark.asyncio
async def test_e06_empty_label_is_unknown_and_explicit_matching_sap_only_binds_context():
    reader = ProductDetailReader(DETAIL_FIXTURE | {"sapId": "2017", "labelCharacteristics": [],
                                                 "mainCharacteristics": [], "features": []})
    result = await catalog.read_product_detail(reader, "410", "4216657", DETAIL_TITLE)
    assert result["scope"] == "selected_store_product_detail" and result["detail_branch_verified"]
    assert result["label_state"] == "empty" and not result["nutrition_verified"]
    assert "protein_g" not in result and "kcal" not in result


@pytest.mark.asyncio
async def test_e06_local_entry_uses_same_worker_budget_and_does_not_retry_block(tmp_path, monkeypatch):
    instances = []
    class Worker(ProductDetailReader):
        blocked = False
        def __init__(self, transport):
            super().__init__()
            self.closed = False
            instances.append(self)
        async def with_worker(self, operation, **kwargs):
            if self.blocked:
                return SourceResult(source="perekrestok", status="network_blocked", error_code="access_check",
                    browser_evidence={"failure_scope": "branch", "http_status": 403})
            return await operation()
        async def close(self):
            self.closed = True
    monkeypatch.setattr(catalog, "Perekrestok", Worker)
    result = await catalog.inspect_catalog(SimpleNamespace(runtime=tmp_path), "410", max_requests=5,
                                           product_id="4216657", expected_name=DETAIL_TITLE)
    assert result["status"] == "observed" and result["request_budget"] == {"used": 5, "limit": 5}
    assert instances[-1].closed and current_budget.get() is None
    Worker.blocked = True
    result = await catalog.inspect_catalog(SimpleNamespace(runtime=tmp_path), "410",
                                           product_id="4216657", expected_name=DETAIL_TITLE)
    assert result["status"] == "network_blocked" and result["http_status"] == 403
    assert result["failure_scope"] == "branch" and result["request_budget"]["used"] == 0
    assert len(instances) == 2 and instances[-1].calls == [] and instances[-1].closed


def test_e06_detail_permission_only_accepts_exact_bodyless_official_plu_route():
    assert allowed_route("catalog/product/plu4216657")
    for route, method, body in [("catalog/product/4216657", "GET", None),
                               ("catalog/product/plu4216657", "GET", {}),
                               ("catalog/product/plu4216657", "POST", {}),
                               ("catalog/product/plu4216657/reviews", "GET", None),
                               ("catalog/product/plu4216657?store=410", "GET", None),
                               ("catalog/product/plu0", "GET", None)]:
        assert not allowed_route(route, method, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("parameters", [
    {"product_id": "4216657"},
    {"product_id": "4216657", "expected_name": "Творог"},
    {"product_id": "plu4216657", "expected_name": DETAIL_TITLE},
    {"product_id": "4216657", "expected_name": DETAIL_TITLE, "category_id": "117"},
    {"expected_name": DETAIL_TITLE},
])
async def test_e06_invalid_diagnostic_request_does_not_start_worker(parameters):
    with pytest.raises(ValueError):
        await catalog.inspect_catalog(SimpleNamespace(), "410", **parameters)


LABEL_SKUS = {
    "4216657": DETAIL_TITLE,
    "4274201": "Творог Простоквашино Нежный мягкий 5%, 170г",
    "4331301": "Творог обезжиренный 0.5% Молочный Знак, 180г",
}


def label_queue_seed():
    return {
        "source": "perekrestok", "sales_channel": "direct", "status": "observed",
        "source_url": catalog.API + "catalog/product/feed",
        "scope": "selected_store_category_feed", "selected_store_verified": True,
        "selected_store": {"id": "410", "address": CATALOG_TREE_ADDRESS}, "selected_sap_id": "2017",
        "request_filter": {"category": 117},
        "pages": [{
            "observed_at": "2026-12-03T15:22:30Z",
            "sku_rows": [*LABEL_SKUS, "1234"],
            "offers": [{"catalog_product_id": "4216657", "name": DETAIL_TITLE, "price_rub": 47.99}],
            "product_observations": [
                {"sku": sku, "name": title, "price_rejection": "quantity_terms_unconfirmed"}
                for sku, title in list(LABEL_SKUS.items())[1:]
            ],
        }],
    }


class LabelQueueWorker(ProductDetailReader):
    def __init__(self, transport=None):
        super().__init__()
        self.failures = {}
        self.access_http_status = None

    async def with_worker(self, operation, **kwargs):
        return await operation()

    async def close(self):
        pass

    async def rpc(self, route, method="GET", body=None):
        if not route.startswith("catalog/product/plu"):
            return await super().rpc(route, method, body)
        consume()
        self.calls.append((route, method, body))
        sku = route.removeprefix("catalog/product/plu")
        self.access_http_status = self.failures.get(sku)
        if self.access_http_status:
            raise catalog.NetworkBlocked()
        return self.detail | {"plu": sku, "title": LABEL_SKUS[sku], "masterData": {"plu": sku}}


@pytest.mark.asyncio
async def test_e06_category_label_queue_reuses_context_and_resumes_without_repeating(tmp_path, monkeypatch):
    workers = []

    def worker(transport):
        instance = LabelQueueWorker(transport)
        workers.append(instance)
        return instance

    monkeypatch.setattr(catalog, "Perekrestok", worker)
    seed = label_queue_seed()
    transport = SimpleNamespace(runtime=tmp_path)
    first = await catalog.inspect_catalog(transport, "410", labels_from=seed)
    assert first["request_budget"] == {"used": 6, "limit": 6}
    assert first["pending_skus"] == 1 and first["missing_exact_variant"] == 1
    assert first["nutrition_verified_skus"] == 2 and first["complete_kbju_skus"] == 0
    assert all(not row["detail_branch_verified"] and "price_rub" not in row for row in first["attempts"])
    assert [route for route, _, _ in workers[-1].calls] == [
        "shop/points", "delivery/mode/pickup/410", "user/current", "catalog/product/plu4216657",
        "catalog/product/plu4274201", "user/current",
    ]
    bad_resume = deepcopy(first)
    bad_resume["attempts"][0]["selected_sap_id"] = "OTHER"
    with pytest.raises(ValueError, match="label_resume_unverified"):
        await catalog.inspect_catalog(transport, "410", labels_from=seed, labels_previous=bad_resume)
    bad_resume["attempts"][0]["selected_sap_id"] = "2017"
    bad_resume["attempts"][0]["product_identity_verified"] = False
    with pytest.raises(ValueError, match="label_resume_unverified"):
        await catalog.inspect_catalog(transport, "410", labels_from=seed, labels_previous=bad_resume)
    first["attempts"][0]["unrelated_private_payload"] = "private-fixture-sentinel"
    second = await catalog.inspect_catalog(transport, "410", labels_from=seed, labels_previous=first)
    del first["attempts"][0]["unrelated_private_payload"]
    assert second["request_budget"] == {"used": 5, "limit": 6}
    assert second["attempts"][:2] == first["attempts"]
    assert second["pending_skus"] == 0 and second["nutrition_verified_skus"] == 3
    assert [route for route, _, _ in workers[-1].calls if route.startswith("catalog/product")] == [
        "catalog/product/plu4331301",
    ]
    done = await catalog.inspect_catalog(transport, "410", labels_from=seed, labels_previous=second)
    assert done["request_budget"]["used"] == 0 and len(workers) == 2
    seed["pages"][0]["sku_rows"][-1] = "1235"
    with pytest.raises(ValueError, match="label_resume_unverified"):
        await catalog.inspect_catalog(transport, "410", labels_from=seed, labels_previous=second)
    assert len(workers) == 2


@pytest.mark.asyncio
async def test_e06_label_report_counts_only_confirmed_catalog_fields_and_replays_offline(tmp_path, monkeypatch):
    seed = label_queue_seed()
    page = seed["pages"][0]
    stamp = page["observed_at"]
    page["offers"][0].update(price_basis="package", observed_at=stamp, availability="confirmed",
                             stock_observed_at=stamp, stock_evidence="perekrestok_retail_feed_balance_state")
    page["product_observations"].extend([
        {"sku": "4216657", "name": DETAIL_TITLE},
        {"sku": "1234", "name": "Творог без фасовки"},
    ])
    availability = {"4216657": "confirmed", "4274201": "unavailable", "1234": "confirmed"}
    for row in page["product_observations"]:
        row["availability"] = availability.get(row["sku"], "unknown")
        if row["availability"] != "unknown":
            row.update(stock_observed_at=stamp, stock_evidence="perekrestok_retail_feed_balance_state")

    workers = []

    class LabelWorker(LabelQueueWorker):
        def __init__(self, transport):
            super().__init__(transport)
            workers.append(self)

        async def rpc(self, route, method="GET", body=None):
            data = await super().rpc(route, method, body)
            if route == "catalog/product/plu4216657":
                data["features"] = [{"title": "Пищевая ценность на 100 г", "items": [
                    {"title": "Ккал", "displayValues": ["120 ккал"]},
                    {"title": "Белки", "displayValues": ["16 г"]},
                    {"title": "Жиры", "displayValues": ["5 г"]},
                    {"title": "Углеводы", "displayValues": ["3 г"]},
                ]}]
            elif route == "catalog/product/plu4331301":
                data["title"] = data["title"].replace("180г", "170г")
            return data

    monkeypatch.setattr(catalog, "Perekrestok", LabelWorker)
    transport = SimpleNamespace(runtime=tmp_path)
    result = await catalog.inspect_catalog(transport, "410", max_requests=13, labels_from=seed)
    assert result["request_budget"] == {"used": 7, "limit": 13}
    assert result["missing_exact_variant"] == 1 and result["pending_skus"] == 0
    assert result["nutrition_verified_skus"] == 2 and result["complete_kbju_skus"] == 1
    assert result["attempts"][2]["error_code"] == "product_variant_unverified"
    assert result["field_coverage"] == {
        "assortment": {"confirmed": 4, "total": None, "total_basis": "unknown"},
        "price": {"confirmed": 1, "total": 4},
        "availability": {"confirmed": 3, "total": 4},
        "nutrition": {"confirmed": 1, "total": 4, "bases": {"100g": 1, "100ml": 0}},
        "exact_name": {"confirmed": 2, "total": 4},
        "working_photo": {"confirmed": 0, "total": 4},
        "complete_card": {"confirmed": 0, "total": 4},
    }
    replay = await catalog.inspect_catalog(transport, "410", max_requests=4, labels_from=seed, labels_previous=result)
    assert replay["request_budget"] == {"used": 0, "limit": 4} and len(workers) == 1
    assert replay["field_coverage"] == result["field_coverage"] and replay["attempts"] == result["attempts"]


@pytest.mark.asyncio
@pytest.mark.parametrize("second_block_failure", [None, "http_forbidden", "context_unverified", "timeout"],
                         ids=["both-blocks-confirmed", "second-check-403", "second-check-wrong-sap", "404-then-timeout"])
async def test_e06_category_labels_use_two_confirmed_blocks_in_one_worker(tmp_path, monkeypatch, second_block_failure):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from itertools import count

    extras = {str(4400000 + index): f"Творог контрольный {index}, 180г" for index in range(5)}
    titles = LABEL_SKUS | extras
    sku_order = list(titles)
    seed = label_queue_seed()
    page = seed["pages"][0]
    page["sku_rows"].extend(extras)
    page["product_observations"].extend({"sku": sku, "name": name} for sku, name in extras.items())
    (tmp_path / "background-x5.json").write_text(json.dumps({
        "enabled": True, "python": "fixture-python", "browser": "fixture-browser",
    }))

    launches = []

    class Input:
        def __init__(self):
            self.requests = []

        def write(self, data):
            self.requests.append(json.loads(data))

        async def drain(self):
            pass

    async def spawn(*args, **kwargs):
        output = Input()
        launches.append(output.requests)
        return SimpleNamespace(stdin=output, returncode=0)

    async def receive(self, timeout):
        calls = self.process.stdin.requests
        if not calls:
            return {"ready": True}
        route = calls[-1]["route"]
        if route == "shop/points":
            content = {"items": [{"id": 410, "location": {"coordinates": [STORE.longitude, STORE.latitude]}}]}
        elif route in {"delivery/mode/pickup/410", "user/current"}:
            content = deepcopy(CATALOG_TREE_CONTEXT)
            if route == "user/current" and len(launches) == 1 and len(calls) == 13:
                if second_block_failure == "http_forbidden":
                    return {"status": 403, "data": {"private": "private-fixture-sentinel"}}
                if second_block_failure == "context_unverified":
                    content["shop"]["sapId"] = "OTHER"
        else:
            prefix = "catalog/product/plu"
            assert route.startswith(prefix)
            sku = route.removeprefix(prefix)
            if second_block_failure == "timeout" and len(launches) == 1:
                if sku == sku_order[4]:
                    return {"status": 404, "data": None}
                if sku == sku_order[5]:
                    raise asyncio.TimeoutError
            content = DETAIL_FIXTURE | {"plu": sku, "title": titles[sku],
                                        "masterData": DETAIL_FIXTURE["masterData"] | {"plu": sku}}
        return {"status": 200, "data": {"content": content}}

    async def no_wait(_seconds):
        pass

    clock = datetime(2026, 12, 4, tzinfo=timezone.utc)
    ticks = count()
    monkeypatch.setattr(catalog, "now", lambda: (clock + timedelta(seconds=next(ticks))).isoformat())
    monkeypatch.setattr(Perekrestok, "receive", receive)
    monkeypatch.setattr("grocery.perekrestok.asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr("grocery.perekrestok.asyncio.sleep", no_wait)

    selection = ["shop/points", "delivery/mode/pickup/410", "user/current"]
    product_routes = [f"catalog/product/plu{sku}" for sku in sku_order]
    transport = SimpleNamespace(runtime=tmp_path)
    first = await catalog.inspect_catalog(transport, "410", max_requests=13, labels_from=seed)
    requested = 10 if second_block_failure == "timeout" else 13
    assert first["request_budget"] == {"used": requested, "limit": 13}
    assert first["scope"] == "category_product_labels" and first["eligible_skus"] == 8
    assert first["missing_exact_variant"] == 1 and first["full_assortment_verified"] is False
    expected_routes = [*selection, *product_routes[:4], "user/current", *product_routes[4:], "user/current"]
    assert [[call["route"] for call in run] for run in launches] == [expected_routes[:requested]]
    accepted_count = 4 if second_block_failure else 8
    assert first["pending_skus"] == 8 - accepted_count
    assert first["nutrition_verified_skus"] == accepted_count
    assert [attempt["sku"] for attempt in first["attempts"]] == sku_order[:accepted_count]
    assert all(attempt["nutrition_observed_at"] == attempt["observed_at"] for attempt in first["attempts"])
    if second_block_failure is None:
        assert first["status"] == "observed" and first["new_detail_requests"] == 8
        assert first["attempts"][3]["context_checked_at"] < first["attempts"][4]["observed_at"]
        return

    assert first["error_code"] == second_block_failure and first["failure_scope"] == "branch"
    if second_block_failure == "http_forbidden":
        assert first["status"] == "network_blocked" and first["http_status"] == 403
    else:
        expected_status = "network_blocked" if second_block_failure == "timeout" else "partial"
        assert first["status"] == expected_status and "http_status" not in first
    assert "private-fixture-sentinel" not in json.dumps(first)
    accepted = deepcopy(first["attempts"])
    resumed = await catalog.inspect_catalog(transport, "410", max_requests=13, labels_from=seed, labels_previous=first)
    assert resumed["status"] == "observed" and resumed["request_budget"] == {"used": 8, "limit": 13}
    assert resumed["pending_skus"] == 0 and resumed["nutrition_verified_skus"] == 8
    assert resumed["seed_fingerprint"] == first["seed_fingerprint"]
    assert len(launches) == 2 and [call["route"] for call in launches[-1]] == [
        *selection, *product_routes[4:], "user/current",
    ]
    assert resumed["attempts"][:4] == first["attempts"] == accepted
    assert [attempt["sku"] for attempt in resumed["attempts"]] == sku_order
    assert resumed["attempts"][4]["observed_at"] > accepted[-1]["context_checked_at"]


@pytest.mark.asyncio
async def test_e06_category_label_404_preserves_other_labels_but_denial_stops_reads():
    queue = catalog.category_label_queue(label_queue_seed(), "410")
    reader = LabelQueueWorker()
    reader.failures["4216657"] = 404
    report = await catalog.read_category_labels(reader, queue, [], 2)
    assert report["attempts"][0]["error_code"] == "label_detail_not_found"
    assert "availability" not in report["attempts"][0]
    assert report["attempts"][1]["nutrition_verified"] and report["pending_skus"] == 1

    reader = LabelQueueWorker()
    reader.failures["4216657"] = 403
    with pytest.raises(catalog.NetworkBlocked):
        await catalog.read_category_labels(reader, queue, [], 2)
    assert reader.calls[-1][0] == "catalog/product/plu4216657"
    assert len(reader.calls) == 4


@pytest.mark.asyncio
async def test_e06_category_labels_do_not_checkpoint_after_branch_changed():
    queue = catalog.category_label_queue(label_queue_seed(), "410")
    reader = LabelQueueWorker()
    reader.after["shop"]["sapId"] = "OTHER"
    attempts = []
    with pytest.raises(ValueError):
        await catalog.read_category_labels(reader, queue, attempts, 2)
    assert len(reader.calls) == 6 and not attempts


def photo_queue_seed():
    seed = label_queue_seed()
    page = seed["pages"][0]
    page["offers"][0].update(price_basis="package", observed_at=page["observed_at"])
    page["product_observations"].insert(0, {"sku": "4216657", "name": DETAIL_TITLE})
    for row in page["product_observations"]:
        row["photo_urls"] = [f"https://tsx.x5static.net/{row['sku']}.png"]
    return seed


def tiny_product_photo(color):
    import io
    from PIL import Image

    with io.BytesIO() as data, Image.new("RGB", (2, 2), color) as image:
        image.save(data, format="PNG")
        return data.getvalue()


def test_e06_category_feed_keeps_exact_photo_when_ordinary_price_is_missing():
    from collections import Counter

    row = deepcopy(ROW)
    row["image"] = {"publicUrl": "https://tsx.x5static.net/4274867.png"}
    missing_price = deepcopy(row)
    missing_price["masterData"].update(plu="4274201", slug="tvorog")
    missing_price.update(title=LABEL_SKUS["4274201"], priceTag=None)
    stamp = "2026-12-03T15:22:30Z"
    offers, rows = catalog.category_product_evidence(
        [row, missing_price], ["4274867", "4274201"], STORE, stamp, Counter())
    assert [offer["catalog_product_id"] for offer in offers] == ["4274867"]
    assert [(item["sku"], item["name"], item["photo_urls"]) for item in rows] == [
        ("4274867", ROW["title"], [row["image"]["publicUrl"]]),
        ("4274201", LABEL_SKUS["4274201"], [row["image"]["publicUrl"]]),
    ]
    assert rows[1]["price_rejection"] == "ordinary_price_missing"
    seed = label_queue_seed()
    seed["pages"][0].update(sku_rows=[item["sku"] for item in rows], offers=offers,
                            product_observations=rows)
    queue = catalog.category_label_queue(seed, "410")
    assert set(queue["candidates"]) == {"4274867", "4274201"}
    # A shared placeholder cannot certify photos of two different variants.
    assert queue["photo_candidates"] == {}
    rows[1]["photo_urls"] = ["https://tsx.x5static.net/4274201.png"]
    queue = catalog.category_label_queue(seed, "410")
    assert queue["photo_candidates"]["4274201"] == (rows[1]["photo_urls"][0], stamp)


@pytest.mark.asyncio
async def test_e06_photo_cli_budget_and_resume_keep_labels_and_original_timestamps(tmp_path, monkeypatch):
    import hashlib
    import importlib.util
    import httpx
    from grocery.budget import BudgetClient

    seed = photo_queue_seed()
    monkeypatch.setattr(catalog, "Perekrestok", LabelQueueWorker)
    labels = await catalog.inspect_catalog(SimpleNamespace(runtime=tmp_path), "410", labels_from=seed)
    original_attempts = deepcopy(labels["attempts"])
    original_seed = deepcopy(seed)
    monkeypatch.setattr(catalog, "Perekrestok", lambda *_: pytest.fail("Photo mode opened a catalog worker"))
    bodies = {sku: tiny_product_photo((index * 70, 20, 40)) for index, sku in enumerate(LABEL_SKUS)}
    calls, clients = [], []

    def handle(request):
        calls.append(str(request.url))
        sku = request.url.path.removesuffix(".png").removeprefix("/")
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=bodies[sku])

    class PhotoTransport:
        def __init__(self, runtime):
            self.http = BudgetClient(transport=httpx.MockTransport(handle))
            clients.append(self.http)

        async def close(self):
            await self.http.aclose()

    spec = importlib.util.spec_from_file_location("perekrestok_photo_cli", Path(__file__).parents[1] / "inspect-perekrestok-catalog.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(cli, "Transport", PhotoTransport)
    args = SimpleNamespace(runtime=tmp_path, store="410", budget_seconds=10, max_requests=1,
        category=None, previous=None, summary=False, product=None, expected_name=None,
        labels_from=seed, labels_resume=labels, verify_photos=True, publish_labels_to=None)
    first = await cli.run(args)
    assert first["request_budget"] == {"used": 1, "limit": 1}
    assert first["pending_photo_skus"] == 2 and first["new_detail_requests"] == 0
    assert first["attempts"] == original_attempts and first["pending_skus"] == labels["pending_skus"]
    assert first["field_coverage"]["working_photo"] == {"confirmed": 1, "total": 4}
    args.labels_resume, args.max_requests = first, 2
    second = await cli.run(args)
    assert second["request_budget"] == {"used": 2, "limit": 2}
    assert second["pending_photo_skus"] == 0 and second["attempts"] == original_attempts
    assert second["photo_checks"]["4216657"] == first["photo_checks"]["4216657"]
    assert second["field_coverage"]["working_photo"] == {"confirmed": 3, "total": 4}
    for sku, check in second["photo_checks"].items():
        assert check["observed_at"] == seed["pages"][0]["observed_at"]
        assert check["sha256"] == hashlib.sha256(bodies[sku]).hexdigest()
    args.labels_resume = second
    done = await cli.run(args)
    assert done["request_budget"]["used"] == 0 and done["photo_checks"] == second["photo_checks"]
    assert calls == [f"https://tsx.x5static.net/{sku}.png" for sku in LABEL_SKUS]
    assert all(client.is_closed for client in clients) and current_budget.get() is None
    assert seed == original_seed and labels["attempts"] == original_attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["invalid_image", "duplicate_bytes", "http_forbidden", "timeout"])
async def test_e06_photo_failures_do_not_create_exact_photo_coverage(case):
    import httpx
    from grocery.budget import BudgetClient

    calls = []
    body = tiny_product_photo((90, 20, 30))

    def handle(request):
        calls.append(str(request.url))
        if case == "http_forbidden" and len(calls) == 2:
            return httpx.Response(403, headers={"Retry-After": "120"})
        if case == "timeout" and len(calls) == 2:
            raise httpx.ReadTimeout("fixture timeout", request=request)
        return httpx.Response(200, headers={"Content-Type": "image/png"},
                              content=b"<html>not an image</html>" if case == "invalid_image" else body)

    seed = photo_queue_seed()
    async with BudgetClient(transport=httpx.MockTransport(handle)) as http:
        result = await catalog.inspect_catalog(SimpleNamespace(http=http), "410", labels_from=seed,
                                                verify_photos=True, max_requests=3)
    assert result["attempts"] == [] and result["full_assortment_verified"] is False
    assert result["request_budget"]["used"] == len(calls) and current_budget.get() is None
    if case in {"http_forbidden", "timeout"}:
        expected = "photo_access_restricted" if case == "http_forbidden" else "photo_timeout"
        assert len(calls) == 2 and result["error_code"] == expected
        if case == "http_forbidden":
            assert result["http_status"] == 403 and result["retry_after"] == "120"
        assert list(result["photo_checks"]) == ["4216657"] and result["pending_photo_skus"] == 2
    else:
        assert len(calls) == 3 and result["pending_photo_skus"] == 0
        assert result["field_coverage"]["working_photo"] == {"confirmed": 0, "total": 4}
        expected = "invalid_image" if case == "invalid_image" else "working"
        assert {check["state"] for check in result["photo_checks"].values()} == {expected}


@pytest.mark.parametrize("change", [
    {"url": "https://tsx.x5static.net/other-sku.png"},
    {"observed_at": "2026-12-02T15:22:30Z"},
    {"checked_at": "2026-12-02T15:22:30Z"},
    {"evidence_listed_at": "2026-12-05T00:00:00Z"},
    {"sha256": "not-a-hash"}, {"mime": "text/html"}, {"state": "unverified"},
])
def test_e06_photo_resume_rejects_replaced_candidate_or_unverified_bytes(change):
    queue = catalog.category_label_queue(photo_queue_seed(), "410")
    url, observed_at = queue["photo_candidates"]["4216657"]
    check = {"state": "working", "url": url, "observed_at": observed_at,
             "checked_at": "2026-12-04T00:00:00Z", "mime": "image/png", "sha256": "a" * 64}
    assert catalog.category_photo_resume({"photo_checks": {"4216657": check}}, queue) == {"4216657": check}
    with pytest.raises(ValueError, match="category_photo_resume_unverified"):
        catalog.category_photo_resume({"photo_checks": {"4216657": check | change}}, queue)
