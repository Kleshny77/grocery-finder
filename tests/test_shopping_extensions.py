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
