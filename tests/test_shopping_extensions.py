import asyncio
from copy import deepcopy
from types import SimpleNamespace
import json

import httpx
import pytest
from fastapi import FastAPI
from grocery.engine import Engine
from grocery.models import SearchRequest,SourceResult,now
from grocery.shopping import SaveList,Selection
from grocery.shopping_api import install
from grocery.jobs import SearchJobs
from grocery import selected_refresh,shopping_api
from grocery.continuation import more,ContinueRequest
from grocery.background_ozon import BackgroundOzon,next_page_number
from grocery.retailer_reviews import magnit,magnit_result
from tests.test_shopping_workflow import item,snapshot,ref
from tests.test_background_ozon import catalog


@pytest.mark.asyncio
async def test_selected_refresh_rejects_changed_branch_and_variant_without_wide_search(tmp_path,monkeypatch):
    engine=Engine(tmp_path);old=item();old.sales_channel='magnit_in_store'
    new=old.model_copy(deep=True);new.price_rub=39;new.observed_at=now()
    async def read(t,o):return new
    monkeypatch.setattr(selected_refresh,'read_magnit',read)
    try:
        result=await selected_refresh.refresh(engine,[old],SearchRequest(query='кола'))
        assert result['items'][0]['status']=='refreshed' and result['items'][0]['price_change_rub']==-31
        assert old.price_rub==70 and result['items'][0]['old']['observed_at']==old.observed_at
        new.store.id='other'
        row=(await selected_refresh.refresh(engine,[old],SearchRequest(query='кола')))['items'][0]
        assert row['status']=='context_changed' and row['current'] is None
        new.store=old.store;new.name='Напиток Evervess вишня 500мл'
        assert (await selected_refresh.refresh(engine,[old],SearchRequest(query='кола')))['items'][0]['status']=='identity_changed'
        old.source='dixy'
        assert (await selected_refresh.refresh(engine,[old],SearchRequest(query='кола')))['items'][0]['status']=='not_supported'
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_saved_list_api_edits_and_concurrent_removal_survive_refresh(tmp_path,monkeypatch):
    e=Engine(tmp_path);a=item();sid,s=snapshot(e,[a]);app=FastAPI();install(app,e,SearchJobs(e.search))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as c:
            r=await c.post('/api/shopping-lists',json={'search_id':sid,'items':[dict(ref(a).model_dump(),quantity=2)]});assert r.status_code==200
            data=r.json();lid=data['id'];iid=data['items'][0]['id']
            assert (await c.patch('/api/shopping-lists/'+lid,json={'quantities':{iid:0}})).status_code==400
            assert (await c.patch('/api/shopping-lists/'+lid,json={'quantities':{iid:3}})).json()['items'][0]['quantity']==3
            async def refreshed(engine,items,req,**kw):
                from grocery.shopping_api import EditList
                current=engine.shopping.read('lists',lid)
                engine.shopping.edit_list(lid,EditList(remove_item_ids=[iid],versions={iid:current['items'][0].get('version',0)}))
                return {'items':[{'current':a.model_dump(),'status':'refreshed','checked_at':now()}]}
            monkeypatch.setattr(shopping_api,'refresh',refreshed)
            r=await c.post('/api/shopping-lists/'+lid+'/refresh',json={})
            assert r.status_code==200 and r.json()['status']=='running'
            r=await c.get('/api/shopping-refresh-jobs/'+r.json()['job_id'])
            assert r.status_code==200 and r.json()['list']['items']==[]
            assert (await c.delete('/api/shopping-lists/'+lid)).json()['deleted']
            assert (await c.get('/api/shopping-lists')).json()['lists']==[]
    finally:await e.transport.close()


@pytest.mark.asyncio
async def test_continuation_preserves_query_old_times_and_rejects_repeated_page(tmp_path,monkeypatch):
    e=Engine(tmp_path);a=item('pyaterochka','37PB');sid,s=snapshot(e,[a]);stamp=a.observed_at
    state={'source':'pyaterochka','store':a.store.model_dump(),'query':'кола','offset':0,'next_offset':10,'limit':10,
           'product_ids':['cola']+[f'first-{i}' for i in range(9)]}
    s.results[0].browser_evidence={'pagination':[state]};s.request.query='Выгодные покупки';s.request.match_queries=['кола']
    b=a.model_copy(deep=True);b.id='second';b.name='Напиток Evervess ваниль 500мл';b.observed_at=now();calls=[]
    async def search(reader,req):
        calls.append(req);return SourceResult(source='pyaterochka',status='ok',offers=[b],browser_evidence={'pagination':[
            dict(state,offset=10,next_offset=20,product_ids=['second']+[f'second-{i}' for i in range(9)])]})
    monkeypatch.setattr('grocery.continuation.BackgroundX5.search',search)
    try:
        r=await more(e,sid,ContinueRequest(source='pyaterochka',store_id='37PB',max_pages=2))
        assert calls[0].query=='кола' and calls[0].catalog_offset==10
        assert r['continuation']['pages_read']==1 and r['continuation']['stop_reason']=='pagination_ignored'
        assert len(s.results[0].offers)==2 and s.results[0].offers[0].observed_at==stamp
    finally:await e.transport.close()


@pytest.mark.asyncio
async def test_perekrestok_page_restart_keeps_other_stores_and_price_channels(tmp_path,monkeypatch):
    from grocery.perekrestok_continuation import PerekrestokContinuation
    from tests.test_magnolia_category import category_api
    from tests.test_perekrestok_labels_engine import LABEL_STAMP, label_store

    engine = Engine(tmp_path)
    old = item('perekrestok','410',110).model_copy(update={
        'id':'410:100001', 'catalog_product_id':'100001', 'observed_at':'2026-12-03T11:00:00+00:00'})
    sibling = item('perekrestok','998',115).model_copy(update={
        'id':'998:100001', 'catalog_product_id':'100001', 'observed_at':'2026-12-03T11:02:00+00:00'})
    promotion = old.model_copy(update={'sales_channel':'edadeal','price_rub':105,
                                      'observed_at':'2026-12-03T11:05:00+00:00'})
    fresh = old.model_copy(update={'id':'410:100002','catalog_product_id':'100002',
                                  'price_rub':120,'observed_at':now()})
    request = SearchRequest(query='кола',sources=['perekrestok'])
    old_page = {'source':old.source,'store':old.store.model_dump(),'sap_id':'2017','query':request.query,
                'page':1,'next_page':2,'detail_offset':0,'next_detail_offset':0,
                'product_ids':['100001'],'processed_product_ids':['100001']}
    search_id = engine._save_snapshot(request,[SourceResult(source=old.source,status='partial',
        offers=[old,sibling,promotion],stores=[old.store,sibling.store],browser_evidence={'pagination':[old_page]})])
    requested_pages = []

    async def with_worker(self, operation, *, ready_timeout):
        return await operation()

    async def read_page(self, req):
        requested_pages.append(self.continuation_state['next_page'])
        if requested_pages[-1] == 2:
            return SourceResult(source=old.source,status='partial',error_code='page_changed',
                stores=[old.store],browser_evidence={'pagination_restart_sap_id':'2017'})
        page = old_page | {'next_page':None,'product_ids':['100002'],'processed_product_ids':['100002']}
        return SourceResult(source=old.source,status='ok',offers=[fresh],stores=[old.store],
            browser_evidence={'pagination':[page]})

    monkeypatch.setattr(PerekrestokContinuation,'with_worker',with_worker)
    monkeypatch.setattr(PerekrestokContinuation,'read_catalog',read_page)
    _, label_reads = label_store(monkeypatch,tmp_path)
    try:
        async with category_api(engine) as api:
            response = (await api.post('/api/search/'+search_id+'/continue',
                json={'source':old.source,'store_id':'410','max_pages':2})).raise_for_status().json()
        assert requested_pages == [2,1]
        assert response['continuation']['pages_read'] == 1
        saved = engine._get_snapshot(search_id).results[0].offers
        assert [(o.store.id,o.sales_channel,o.id,o.price_rub,o.observed_at) for o in saved] == [
            (o.store.id,o.sales_channel,o.id,o.price_rub,o.observed_at) for o in (sibling,promotion,fresh)]
        assert label_reads == [['100002']]
        assert [o.nutrition.protein for o in saved] == [None,None,16]
        assert saved[-1].metrics['nutrition_observation']['observed_at'] == LABEL_STAMP
    finally:
        await engine.transport.close()


@pytest.mark.parametrize('max_pages',[1,2])
@pytest.mark.asyncio
async def test_perekrestok_query_queue_retains_safe_startup_failure(tmp_path,monkeypatch,max_pages):
    from grocery.perekrestok_continuation import PerekrestokContinuation
    from tests.test_magnolia_category import category_api

    engine = Engine(tmp_path)
    offer = item('perekrestok','1087')
    request = SearchRequest(query='яйца',sources=[offer.source])
    page = {'source':offer.source,'store':offer.store.model_dump(),'sap_id':'1087','query':request.query,
            'page':1,'next_page':2,'next_detail_offset':0,'product_ids':['100001']}
    search_id = engine._save_snapshot(request,[SourceResult(source=offer.source,status='partial',
        offers=[offer],stores=[offer.store],browser_evidence={'pagination':[page]})])
    row, = engine.catalog_queue.rows()
    diagnostic = {'error':'bootstrap_incomplete','navigation_status':200,'bootstrap_status':[],
                  'trace':{'script_responses':4,'api_requests':0,'auth_present':False}}
    calls = []

    async def unreadable(self,*args,**kwargs):
        calls.append(self.id)
        return SourceResult(source=self.id,status='network_blocked',error_code='catalog_layout_unverified',
            browser_evidence={'failure_scope':'source','startup':diagnostic|{'private':'redaction-fixture'}})

    monkeypatch.setattr(PerekrestokContinuation,'search',unreadable)
    monkeypatch.setattr(PerekrestokContinuation,'with_worker',unreadable)
    try:
        async with category_api(engine) as api, asyncio.timeout(10):
            opened = (await api.post('/api/catalog-queue/continue',json={
                'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],'max_pages':max_pages,
            })).raise_for_status().json()
            path = '/api/catalog-queue/jobs/'+opened['job_id']
            result = opened
            while result['status']=='running':
                result = (await api.get(path)).raise_for_status().json()
        async with category_api(engine) as api:
            saved = (await api.get(path)).raise_for_status().json()
        assert saved == result
        assert result['startup'] == diagnostic
        assert 'redaction-fixture' not in json.dumps(result)
        assert result['status']=='catalog_layout_unverified' and result['failure_scope']=='source'
        assert result['pages_read']==result['request_budget']['used']==0
        assert calls == ['perekrestok']
        assert engine.catalog_queue.get(row['id'])['state']['next_page']==2
        assert engine._get_snapshot(search_id).results[0].offers == [offer]
    finally:
        await engine.transport.close()


def x5_boundary_snapshot(tmp_path, *, mutation=None, refusal=None, refusal_offset=0, response_override=None):
    """One exact SAP, an old window and mutable native search responses."""
    from grocery.budget import consume

    engine = Engine(tmp_path)
    old = item('pyaterochka','T001',91,name='Напиток Кола 500мл')
    old.id = old.catalog_product_id = '1000001'
    old.observed_at = '2026-12-03T12:00:00+00:00'
    ids = [str(1000001 + i) for i in range(30)]
    live = ids[1:] if mutation == 'delete' else ids.copy()
    if mutation == 'reorder':
        live[0], live[1] = live[1], live[0]
    request = SearchRequest(query='кола',sources=['pyaterochka'],pyaterochka_store='T001',per_source_limit=10,
                            location={'address':old.store.address,'latitude':old.store.latitude,
                                      'longitude':old.store.longitude,'radius_m':1000})
    state = {'source':'pyaterochka','store':old.store.model_dump(),'query':request.query,
             'offset':0,'next_offset':10,'limit':10,'product_ids':ids[:10],
             'processed_product_ids':ids[:10]}
    search_id = engine._save_snapshot(request,[SourceResult(source='pyaterochka',status='ok',offers=[old],
        stores=[old.store],browser_evidence={'pagination':[state]})])
    cursor_id = engine.catalog_queue.rows()[0]['id']
    calls = []

    async def native(url, *, params):
        consume()
        calls.append((url,deepcopy(params)))
        if '/cita/v1/stores/' in url:
            return {'sap_code':old.store.id,
                    'address':'Москва, другой адрес, 2' if mutation == 'address' else old.store.address,
                    'lat':old.store.latitude,'lon':old.store.longitude}
        if url.endswith('/search'):
            if response_override is not None and params['offset'] == response_override[0]:
                return response_override[1]
            if refusal is not None and params['offset'] == refusal_offset:
                response = httpx.Response(refusal,request=httpx.Request('GET',url))
                response.raise_for_status()
            window = live[params['offset']:params['offset'] + params['limit']]
            products = [{'plu':sku,'name':old.name,
                'prices':{'regular':120},'is_available':True,'store_id':old.store.id} for sku in window]
            if mutation == 'foreign_row' and params['offset'] == 10:
                products[0]['store_id'] = 'T002'
            return {'store_id':old.store.id,'products':products}
        assert '/products/' in url
        return {'plu':url.rsplit('/',1)[1],'name':old.name,'package_quantity':'500 мл',
                'prices':{'regular':110},'is_available':True,'store_id':old.store.id}

    engine.transport.x5_json = native
    return SimpleNamespace(engine=engine,old=old,ids=ids,request=request,state=state,
                           search_id=search_id,cursor_id=cursor_id,calls=calls)


@pytest.mark.asyncio
async def test_pyaterochka_rechecks_previous_window_before_each_continued_offset(tmp_path):
    case = x5_boundary_snapshot(tmp_path)
    try:
        result = await more(case.engine,case.search_id,ContinueRequest(
            source='pyaterochka',store_id='T001',max_pages=2))
        searches = [params for url,params in case.calls if url.endswith('/search')]
        assert [params['offset'] for params in searches] == [0,10,10,20]
        assert all(params['q']=='кола' and params['mode']=='store' and params['limit']==10 for params in searches)
        assert result['continuation']['pages_read'] == 2
        saved = case.engine.catalog_queue.get(case.cursor_id)
        assert saved['state']['next_offset'] == 30
        assert saved['state']['previous_window_verified'] is True
        assert saved['unique_products_read'] == 30
        original = case.engine._get_snapshot(case.search_id).results[0].offers[0]
        assert original.price_rub == 91 and original.observed_at == '2026-12-03T12:00:00+00:00'
    finally:
        await case.engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation',['delete','reorder'])
async def test_pyaterochka_changed_boundary_resets_without_skipping_sku_or_repricing(tmp_path,mutation):
    case = x5_boundary_snapshot(tmp_path,mutation=mutation)
    try:
        result = await more(case.engine,case.search_id,ContinueRequest(
            source='pyaterochka',store_id='T001',max_pages=2))
        assert [params['offset'] for url,params in case.calls if url.endswith('/search')] == [0]
        assert not any('/products/' in url for url,_ in case.calls)
        assert result['pages_read'] == 0 and result['status'] == 'index_restarted'
        saved = case.engine.catalog_queue.get(case.cursor_id)
        assert saved['status'] == 'pending' and saved['state']['next_offset'] == 0
        assert saved['unique_products_read'] == 0 and saved['state']['product_ids'] == []
        assert 'processed_product_ids' not in saved['state']
        original, = case.engine._get_snapshot(case.search_id).results[0].offers
        assert original.price_rub == 91 and original.observed_at == '2026-12-03T12:00:00+00:00'
        if mutation == 'delete':
            # The next bounded job starts at zero and recovers SKU 11, which
            # an unchecked offset 10 would have skipped after deleting SKU 1.
            case.calls.clear()
            resumed = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
            assert resumed['continuation']['pages_read'] == 1
            assert [params['offset'] for url,params in case.calls if url.endswith('/search')] == [0]
            current = case.engine.catalog_queue.get(case.cursor_id)
            assert case.ids[10] in current['state']['processed_product_ids']
            assert original.price_rub == 91 and original.observed_at == '2026-12-03T12:00:00+00:00'
    finally:
        await case.engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('status',[401,403,429])
@pytest.mark.parametrize('offset',[0,10])
async def test_pyaterochka_boundary_access_refusal_stops_before_further_reads(tmp_path,status,offset):
    case = x5_boundary_snapshot(tmp_path,refusal=status,refusal_offset=offset)
    try:
        result = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
        assert [params['offset'] for url,params in case.calls if url.endswith('/search')] == ([0] if offset==0 else [0,10])
        assert not any('/products/' in url for url,_ in case.calls)
        expected = {401:'needs_login',403:'http_forbidden',429:'rate_limited'}[status]
        assert result['pages_read'] == 0 and result['status'] == expected
        saved = case.engine.catalog_queue.get(case.cursor_id)
        assert saved['state']['next_offset'] == 10 and saved['unique_products_read'] == 10
        assert saved['status'] == 'paused' and saved['state']['read_failure']['http_status'] == status
        original, = case.engine._get_snapshot(case.search_id).results[0].offers
        assert original.price_rub == 91 and original.observed_at == '2026-12-03T12:00:00+00:00'
    finally:
        await case.engine.transport.close()


@pytest.mark.asyncio
async def test_pyaterochka_boundary_requires_budget_and_same_branch(tmp_path):
    from grocery.budget import Budget,current_budget

    case = x5_boundary_snapshot(tmp_path)
    token = current_budget.set(Budget(2))
    try:
        result = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
        assert result['pages_read'] == 0 and result['status'] == 'request_budget'
        assert len(case.calls) == 1 and '/cita/v1/stores/' in case.calls[0][0]
        assert case.engine.catalog_queue.get(case.cursor_id)['state']['next_offset'] == 10
    finally:
        current_budget.reset(token)
        await case.engine.transport.close()

    moved = x5_boundary_snapshot(tmp_path/'moved',mutation='address')
    try:
        result = await more(moved.engine,moved.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
        assert result['pages_read'] == 0 and result['status'] == 'context_unverified'
        assert len(moved.calls) == 1 and '/cita/v1/stores/' in moved.calls[0][0]
        assert moved.engine.catalog_queue.get(moved.cursor_id)['state']['next_offset'] == 10
    finally:
        await moved.engine.transport.close()


@pytest.mark.asyncio
async def test_pyaterochka_new_window_with_foreign_row_cannot_commit_ids(tmp_path):
    case = x5_boundary_snapshot(tmp_path,mutation='foreign_row')
    try:
        result = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
        assert result['status'] == 'context_unverified' and result['pages_read'] == 0
        assert [params['offset'] for url,params in case.calls if url.endswith('/search')] == [0,10]
        assert not any('/products/' in url for url,_ in case.calls)
        saved = case.engine.catalog_queue.get(case.cursor_id)
        assert saved['state']['next_offset'] == 10 and saved['unique_products_read'] == 10
        assert saved['state']['processed_product_ids'] == case.ids[:10]
        assert saved['state']['read_failure']['stage'] == 'index'
    finally:
        await case.engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('offset',[0,10])
@pytest.mark.parametrize('bad_page',[
    {'data':{'error':'unreadable'}},
    {'success':False,'products':[]},
    {'products':[None,'unexpected row']},
    {'products':[{'plu':'1000011'},{'id':1000011}]},
    {'products':[{'name':'Товар без артикула'}]},
])
async def test_pyaterochka_malformed_windows_do_not_complete_or_replace_the_catalog(tmp_path,offset,bad_page):
    case = x5_boundary_snapshot(tmp_path,response_override=(offset,bad_page))
    try:
        result = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
        assert result['status'] == ('pagination_unverified' if offset==0 else 'catalog_read_failed')
        assert result['pages_read'] == 0
        assert not any('/products/' in url for url,_ in case.calls)
        saved = case.engine.catalog_queue.get(case.cursor_id)
        assert saved['state']['next_offset'] == 10 and saved['unique_products_read'] == 10
        assert saved['state']['processed_product_ids'] == case.ids[:10]
        assert saved['status'] == 'paused'
        original, = case.engine._get_snapshot(case.search_id).results[0].offers
        assert original.price_rub == 91 and original.observed_at == '2026-12-03T12:00:00+00:00'
    finally:
        await case.engine.transport.close()


@pytest.mark.asyncio
async def test_pyaterochka_only_a_valid_wrapped_empty_window_ends_the_cursor(tmp_path):
    case = x5_boundary_snapshot(tmp_path,response_override=(10,{'data':{'products':[]}}))
    try:
        result = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
        assert result['continuation']['pages_read'] == 1
        saved = case.engine.catalog_queue.get(case.cursor_id)
        assert saved['state']['next_offset'] is None and saved['unique_products_read'] == 10
        assert saved['status'] == 'complete'
    finally:
        await case.engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('code',['page_changed','needs_login','http_forbidden','rate_limited',None])
async def test_x5_worker_keeps_source_access_scope_and_rejected_boundary_status(tmp_path,monkeypatch,code):
    from grocery.background_x5 import BackgroundX5
    from grocery.x5 import PyaterochkaScoped

    binary = tmp_path/'unused-worker'
    binary.touch()
    (tmp_path/'background-x5.json').write_text(json.dumps({
        'enabled':True,'python':str(binary),'browser':str(binary)}))
    store = item('pyaterochka','T001').store
    access = code in {'needs_login','http_forbidden','rate_limited'}
    launches = []

    async def create_process(*args,**kwargs):
        launches.append(args)
        return SimpleNamespace()

    async def ready(self,*args):
        return {'ready':True}

    async def close(self):
        self.process = None

    async def scoped(self,request):
        if access:
            self.failed_stores = {store.id:code}
        return SourceResult(source='pyaterochka',status='partial',error_code=code,stores=[store],
            browser_evidence={'failure_scope':'source' if access else 'branch',
                             **({'read_failure':{'stage':'boundary','code':code}} if code else {})})

    monkeypatch.setattr(asyncio,'create_subprocess_exec',create_process)
    monkeypatch.setattr(BackgroundX5,'receive',ready)
    monkeypatch.setattr(BackgroundX5,'close',close)
    monkeypatch.setattr(PyaterochkaScoped,'search',scoped)
    reader = BackgroundX5(SimpleNamespace(runtime=tmp_path))
    result = await reader.search_with_worker(SearchRequest(query='кола',sources=['pyaterochka'],pyaterochka_store='T001'))
    assert len(launches) == 1
    assert result.browser_evidence['failure_scope'] == ('source' if access else 'branch')
    branch, = result.browser_evidence['branches']
    assert branch['state'] == ('unavailable' if code else 'no_matches')
    assert branch['matched'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('code,status,publisher_delay,terminal',[
    ('needs_login',401,None,False),
    ('http_forbidden',403,None,False),
    ('rate_limited',429,None,False),
    ('catalog_read_failed',503,3600,False),
    ('catalog_read_failed',None,3600,False),
    ('access_check',None,None,False),
    ('needs_login',None,None,False),
    ('http_forbidden',403,None,True),
])
async def test_x5_detail_access_stop_saves_index_prices_and_pauses_other_cursors(
        tmp_path,monkeypatch,code,status,publisher_delay,terminal):
    import time
    from grocery.background_x5 import BackgroundX5
    from grocery.catalog_queue import CatalogQueue

    case = x5_boundary_snapshot(tmp_path)
    stamp = now()
    checked = time.time()
    failure = {'stage':'detail','code':code,
               **({'http_status':status} if status is not None else {}),
               **({'retry_after':checked+publisher_delay} if publisher_delay is not None else {})}
    new_offers = [case.old.model_copy(deep=True,update={
        'id':sku,'catalog_product_id':sku,'price_rub':133.0,'observed_at':stamp}) for sku in case.ids[10:20]]
    calls = []

    async def blocked_detail(self,request):
        calls.append(request.catalog_offset)
        page = {**deepcopy(case.state),'offset':10,'next_offset':None if terminal else 20,
                'product_ids':case.ids[10:20],'processed_product_ids':case.ids[10:20],
                'previous_window_verified':True,'stop_reason':code,'read_failure':failure}
        return SourceResult(source='pyaterochka',status='partial',error_code=code,read_method='native_browser',
            offers=new_offers,stores=[case.old.store],browser_evidence={
                'pagination':[page],'failure_scope':'source','read_failure':failure})

    monkeypatch.setattr(BackgroundX5,'search',blocked_detail)
    try:
        case.engine.price_history.record(case.request,SourceResult(source='pyaterochka',status='ok',offers=[case.old]))
        result = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001',max_pages=2))
        assert calls == [10]
        assert result['continuation']['pages_read'] == 1
        assert result['continuation']['stop_reason'] == code
        assert result['continuation']['failure_scope'] == 'source'
        reopened = CatalogQueue(tmp_path)
        saved = reopened.get(case.cursor_id)
        assert saved['state']['next_offset'] == (None if terminal else 20)
        assert saved['state']['processed_product_ids'] == case.ids[10:20]
        assert saved['state']['read_failure'] == failure
        assert saved['unique_products_read'] == 20 and saved['status'] == 'paused'
        source_pause = reopened.source_retry_after('pyaterochka')
        assert source_pause >= checked+900
        if publisher_delay is not None:
            assert source_pause >= checked+publisher_delay
        assert result['retry_after'] == source_pause
        offers = case.engine._get_snapshot(case.search_id).results[0].offers
        by_id = {offer.id:offer for offer in offers}
        assert by_id[case.old.id].price_rub == 91
        assert by_id[case.old.id].observed_at == '2026-12-03T12:00:00+00:00'
        assert all(by_id[offer.id].price_rub == 133 and by_id[offer.id].observed_at == stamp for offer in new_offers)
        assert all(by_id[offer.id].nutrition.basis == 'unknown' for offer in new_offers)
        with case.engine.price_history.connect() as db:
            history = db.execute('SELECT observed,price FROM prices').fetchall()
        assert ('2026-12-03T12:00:00+00:00',91.0) in history
        assert (stamp,133.0) in history

        # Another address cursor cannot bypass the persisted source refusal.
        other = case.old.model_copy(deep=True)
        other.store = other.store.model_copy(update={'id':'T002'})
        other_state = {**deepcopy(case.state),'store':other.store.model_dump()}
        other_request = case.request.model_copy(update={'pyaterochka_store':'T002'})
        other_id = case.engine._save_snapshot(other_request,[SourceResult(source='pyaterochka',status='ok',
            offers=[other],stores=[other.store],browser_evidence={'pagination':[other_state]})])
        paused = await more(case.engine,other_id,ContinueRequest(source='pyaterochka',store_id='T002'))
        assert paused['status'] == 'backoff' and paused['failure_scope'] == 'source'
        assert paused['retry_after'] == source_pause and calls == [10]
        assert reopened.next() is None
        if terminal:
            end = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
            assert end['status'] == 'no_next_page' and calls == [10]
    finally:
        await case.engine.transport.close()


def test_x5_source_pause_requires_typed_access_or_retry_after():
    from grocery.catalog_queue import x5_access_retry_after

    state = {'source':'pyaterochka','stop_reason':'catalog_read_failed',
             'read_failure':{'stage':'detail','code':'catalog_read_failed','http_status':503}}
    assert x5_access_retry_after(state,'catalog_read_failed',1000) == 0
    for publisher in (None,True,'2000',float('nan'),float('inf')):
        state['read_failure']['retry_after'] = publisher
        assert x5_access_retry_after(state,'catalog_read_failed',1000) == 0
    state['read_failure']['retry_after'] = 2500
    assert x5_access_retry_after(state,'catalog_read_failed',1000) == 2500
    assert x5_access_retry_after(state,'request_budget',1000) == 0
    assert x5_access_retry_after({**state,'source':'ozon_fresh'},'catalog_read_failed',1000) == 0


@pytest.mark.asyncio
async def test_x5_repeated_initial_detail_refusal_pauses_source_without_rewinding_live_cursor(tmp_path):
    import time
    from grocery.catalog_queue import CatalogQueue

    case = x5_boundary_snapshot(tmp_path)
    try:
        advanced = {**deepcopy(case.state),'offset':10,'next_offset':20,
                    'product_ids':case.ids[10:20],'processed_product_ids':case.ids[10:20],
                    'read_at':time.time()}
        case.engine.catalog_queue.record(case.request,advanced,advance=True,pages_read=1)
        before = case.engine.catalog_queue.get(case.cursor_id)
        assert before['state']['next_offset'] == 20
        checked = time.time()
        refusal = {'stage':'detail','code':'rate_limited','http_status':429,'retry_after':checked+3600}
        initial = {**deepcopy(case.state),'stop_reason':'rate_limited','read_failure':refusal,'read_at':checked}
        case.engine._save_snapshot(case.request,[SourceResult(source='pyaterochka',status='partial',
            error_code='rate_limited',offers=[case.old],stores=[case.old.store],
            browser_evidence={'pagination':[initial],'failure_scope':'source','read_failure':refusal})])
        reopened = CatalogQueue(tmp_path)
        assert reopened.get(case.cursor_id) == before
        assert reopened.source_retry_after('pyaterochka') >= checked+3600
        blocked = await more(case.engine,case.search_id,ContinueRequest(source='pyaterochka',store_id='T001'))
        assert blocked['status'] == 'backoff' and blocked['failure_scope'] == 'source'
        assert not case.calls and reopened.next() is None
    finally:
        await case.engine.transport.close()


@pytest.mark.asyncio
async def test_ozon_continuation_checks_page_and_address_before_details():
    p=BackgroundOzon(SimpleNamespace());p.continuation_state={'next_page':2,'next_detail_offset':0}
    calls=[]
    async def page(path):calls.append(path);return catalog()
    p.page=page
    r=await p.read_catalog(SearchRequest(query='кола'))
    assert r.error_code=='pagination_ignored' and len(calls)==1
    d=catalog();d['widgetStates']['infiniteVirtualPaginator-1']=json.dumps({'nextPage':'/category/supermarket-25000/?miniapp=supermarket&text=кола&page=2'})
    assert next_page_number(d,'кола',1)==2 and next_page_number(d,'кола',2) is None
    d['widgetStates']['infiniteVirtualPaginator-1']=json.dumps({'nextPage':'https://evil.test/category/?miniapp=supermarket&text=кола&page=2'})
    assert next_page_number(d,'кола',1) is None


@pytest.mark.asyncio
async def test_magnit_review_variant_guard_counts_and_no_author_data():
    o=item(name='Творог Моя цена обезжиренный 180г',size=180);o.id='1000567638';o.amount_unit='g'
    info={'object_info':{'id':o.id,'title':o.name,'average_rating':4.8,'count_ratings':2640,'count_reviews':249}}
    data={'reviews':[{'status':'published','comment':'Для запеканки хорошо','dateCreated':'2026-11-07T06:47:35+00:00','rating':5,'nameUser':'private'},
        {'status':'published','comment':'external','isExternal':True},{'status':'rejected','comment':'rejected'}]}
    r=magnit_result(o,info,data)
    assert r['status']=='reviews_observed' and r['rating_count']==2640 and r['review_count']==249
    assert r['returned_review_count']==1 and 'private' not in str(r)
    bad=deepcopy(info);bad['object_info']['title']='Творог Моя цена обезжиренный 200г';calls=[]
    async def get(url,**kw):calls.append(url);return bad
    r=await magnit(SimpleNamespace(json=get),o)
    assert r['status']=='variant_not_verified' and len(calls)==1


@pytest.mark.asyncio
async def test_time_budget_keeps_completed_sources(tmp_path):
    e=Engine(tmp_path)
    async def source(name,req):
        if name=='pyaterochka':await asyncio.sleep(20)
        return SourceResult(source=name,status='ok',offers=[item(name)])
    e.run_source=source;jobs=SearchJobs(e.search)
    req=SearchRequest(query='кола',sources=['magnit','pyaterochka']).model_copy(update={'budget_seconds':.03})
    try:
        result=await jobs.start(req,wait_seconds=.2)
        assert result['stop_reason']=='time_limit' and result['matched_offers']==1 and result['search_id']
    finally:
        for job in jobs.jobs.values():job.expiration.cancel()
        await e.transport.close()


@pytest.mark.asyncio
async def test_x5_live_shape_separates_package_quantity_from_name():
    from pathlib import Path
    d=json.loads((Path(__file__).parent/'fixtures/x5_selected_detail.json').read_text())
    image = 'https://catalog-images.x5static.net/product/3634908.jpg'
    d['media'] = {'image_links': {'normal': image}}
    old=item('pyaterochka','37PB',name='Творог Лебедяньмолоко 9% БЗМЖ 300г',size=300)
    old.id='3634908';old.amount_unit='g'
    class Reader:
        catalog_base='https://5d.5ka.ru/api'
        async def store_payload(self,req):return {}
        def parse_stores(self,data,req):return [old.store],[]
        async def get(self,*args,**kw):return d
    request = SearchRequest(query='творог')
    new=await selected_refresh.read_x5(Reader(),old,request)
    assert new.amount==300 and new.amount_unit=='g' and new.ingredients
    assert selected_refresh.same_variant(old,new)
    assert new.catalog_product_id == old.id
    photo = new.metrics['product_photo']
    assert (photo['sku'],photo['images'],photo['observed_at']) == (old.id,[image],new.observed_at)
    assert 'verification' not in photo

    d['media'] = []
    assert (await selected_refresh.read_x5(Reader(),new,request)).metrics['product_photo'] == photo
    d['package_quantity']='200 г'
    changed = await selected_refresh.read_x5(Reader(),new,request)
    assert not selected_refresh.same_variant(old,changed) and 'product_photo' not in changed.metrics

    class WrongBranch(Reader):
        async def get(self,*args,**kw):return {'data':d,'storeId':'33BA'}

    assert await selected_refresh.read_x5(WrongBranch(),old,request) is None


@pytest.mark.asyncio
async def test_selected_x5_missing_card_does_not_stop_following_product(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    first = item('pyaterochka','37PB',name='Творог 180г',size=180)
    second = first.model_copy(update={'id':'second'})

    async def operation(self, request, callback):
        await callback(self)

    async def read(reader, old, request, stores):
        if old.id == first.id:
            request = httpx.Request('GET', 'https://5d.5ka.ru/')
            httpx.Response(404, request=request).raise_for_status()
        return old

    monkeypatch.setattr(selected_refresh.BackgroundX5, 'operation', operation)
    monkeypatch.setattr(selected_refresh, 'read_x5', read)
    engine = SimpleNamespace(transport=SimpleNamespace(), search_lock=asyncio.Lock())
    result = await selected_refresh.refresh(engine,[first, second],SearchRequest(query='творог'))
    assert [r['status'] for r in result['items']] == ['unconfirmed','refreshed']


@pytest.mark.asyncio
async def test_basket_counts_same_branch_channels_as_one_stop(tmp_path):
    from grocery.shopping import BasketRequest,Need,optimize
    e=Engine(tmp_path);cola=item('pyaterochka','37PB',40);cola.sales_channel='edadeal'
    curd=item('pyaterochka','37PB',100,name='Творог Teos греческий 140г',size=140);curd.id='curd';curd.amount_unit='g'
    sid,s=snapshot(e,[cola,curd]);s.request.match_queries=['кола','творог']
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'code':'Ok','distances':[[0,50],[50,0]]}))) as c:
            r=await optimize(e,sid,BasketRequest(needs=[Need(reference=ref(o),amount=1,unit='package') for o in [cola,curd]],max_stores=1),c)
        assert r['status']=='ok' and r['plans'][0]['total_rub']==140
        assert r['plans'][0]['store_count']==1 and r['plans'][0]['stops'][0]['sales_channels']==['direct','edadeal']
    finally:await e.transport.close()
