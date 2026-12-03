from copy import deepcopy
from types import SimpleNamespace
import pytest
from grocery.models import SearchRequest, Store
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
        return {'sapId': '2017', 'paginator': {'current': body['page']},
                'items': [unknown_step, unknown_terms, BANANAS]}

    reader = Perekrestok(SimpleNamespace())
    reader.rpc = rpc
    reader.access_blocked = False
    request = SearchRequest(query='бананы')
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

            for rows, expected in (
                ([{**row, 'balanceState': 'many'}], 'unconfirmed'),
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
async def test_wrong_shop_in_feed_discards_prices():
    class Reader(Perekrestok):
        def __init__(self):self.access_blocked=False
        async def rpc(self,route,method='GET',body=None):
            if route=='shop/points':return {'items':[{'id':410,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}]}
            if route=='shop/410':return {'id':410,'address':STORE.address,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}
            if route.startswith('delivery/'):return SELECTION
            if route=='user/current':return SELECTION
            return {'sapId':'OTHER','paginator':{'current':1},'items':[ROW]}
    result=await Reader().read_catalog(SearchRequest(query='кола'))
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

    result = await Reader().read_catalog(SearchRequest(query='кола'))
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
@pytest.mark.parametrize('location_shift', [0, .002])
async def test_catalog_restarts_after_verified_page_order_changed(tmp_path, monkeypatch, location_shift):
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
        return {'sapId': '2017', 'paginator': {'current': body['page']}, 'items': feed}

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
        if location_shift:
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
    reader=Reader();result=await reader.read_catalog(SearchRequest(query='кола'))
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
