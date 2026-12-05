import asyncio
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import parse_qs
import httpx
import pytest
from grocery.dixy import Dixy,index_page,matches_article
from grocery.dixy_native import DixyNative
from grocery.models import Location, SearchRequest, SourceResult, Store
from grocery.engine import Engine
from grocery.continuation import ContinueRequest,more
from grocery.eda import MultiCatalog
from grocery.budget import Budget,BudgetExceeded,current_budget
from grocery.transport import NetworkBlocked

ADDRESS='Москва, Тестовая, д. 1'
TEST_LOCATION = Location(address=ADDRESS, latitude=10.0, longitude=20.0, radius_m=1000, source='fixture')


def candidates(start=0):
    return [{'id':str(i),'name':f'Творог марка {i} 200г','price':'0.0','available':True} for i in range(100+start,110+start)]

def row(i,address=ADDRESS):
    return {'id':str(i+10000),'title':f'Творог марка {i} 200г','url':f'/product/curd-{i}/',
            'priceSimple':'79.99','canBuy':True,'symbol':'шт','store':{'storeAddress':address}}


def connect(monkeypatch,mode=None):
    calls=[]
    def handler(req):
        calls.append(req)
        if req.url.host=='sort.diginetica.net':
            start=int(req.url.params['offset'])
            return httpx.Response(200,json={'products':candidates(start),'totalHits':30})
        if req.url.path=='/':return httpx.Response(200)
        if req.method=='POST':
            q=parse_qs(req.content.decode())
            if q['action']==['getSelfPoints']:
                return httpx.Response(200,json=[{'id':'1','geometry':{'coordinates':[TEST_LOCATION.latitude, TEST_LOCATION.longitude]},
                    'properties':{'balloonContentBody':ADDRESS}}])
            assert q['action']==['saveStore'] and q['store_id']==['1']
            assert 'cookie' not in req.headers
            return httpx.Response(200,text=' ',headers={'Set-Cookie':'selected=1; Path=/'})
        assert req.headers['cookie']=='selected=1'
        i=int(req.url.params['searchQuery'])
        if mode=='budget' and i==102:raise BudgetExceeded()
        if mode=='missing' and i==102:
            return httpx.Response(200,json={'query':str(i),'hasCategories':True,'template':'suggestions'})
        product = row(i if mode!='wrong_article' else 999,
                      'Другой адрес' if mode=='wrong_store' else ADDRESS)
        if mode=='hidden_price' and i==102:
            product['hidePrice'] = True
        products = [product, dict(product, priceSimple='199.99')] if mode=='conflicting_prices' and i==102 else [product]
        return httpx.Response(200,json={'products':products})
    monkeypatch.setattr(Dixy,'_client',lambda self:httpx.AsyncClient(base_url='https://dixy.ru',transport=httpx.MockTransport(handler)))
    return calls


@pytest.mark.asyncio
async def test_all_index_articles_are_read_with_real_prices_and_pagination(monkeypatch):
    calls=connect(monkeypatch)
    r=await Dixy(None).search(SearchRequest(query='творог', per_source_limit=10, location=TEST_LOCATION))
    assert len(r.offers)==10 and all(o.price_rub==79.99 and o.store_context_verified for o in r.offers)
    p=r.browser_evidence['pagination'][0]
    assert p['next_offset']==10 and p['total_index_hits']==30 and p['unresolved_product_ids']==[]
    assert not any('listing-json' in str(c.url) for c in calls)
    assert all(o.stock is None for o in r.offers)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['wrong_article','wrong_store','missing','budget','hidden_price','conflicting_prices'])
async def test_unconfirmed_rows_and_budget_keep_honest_partial_page(monkeypatch,mode):
    connect(monkeypatch,mode);r=await Dixy(None).search(SearchRequest(query='творог', per_source_limit=10, location=TEST_LOCATION))
    p=r.browser_evidence['pagination'][0]
    if mode=='wrong_article':assert r.offers==[] and len(p['unresolved_product_ids'])==10
    if mode=='wrong_store':
        assert not any(o.store_context_verified for o in r.offers)
        assert p['unresolved_product_ids']==[str(i) for i in range(100,110)]
    if mode in {'missing','hidden_price','conflicting_prices'}:
        assert len(r.offers)==9 and p['unresolved_product_ids']==['102'] and p['stop_reason'] is None
    if mode=='budget':assert len(r.offers)==2 and p['next_offset']==2 and p['stop_reason']=='request_budget'


@pytest.mark.asyncio
async def test_continuation_adds_same_branch_page_without_relabeling_old_time(tmp_path,monkeypatch):
    connect(monkeypatch);e=Engine(tmp_path);req=SearchRequest(query='творог', per_source_limit=10, location=TEST_LOCATION)
    try:
        first=await Dixy(e.transport).search(req);sid=e._save_snapshot(req,[first]);stamp=first.offers[0].observed_at
        result=await more(e,sid,ContinueRequest(source='dixy',store_id='1'))
        assert result['continuation']['pages_read']==1
        snap=e._get_snapshot(sid);assert len(snap.results[0].offers)==20
        assert snap.results[0].offers[0].observed_at==stamp
        recorded=e.coverage_journal.data['branches']['dixy:1']['last_price_example']
        assert recorded['id'] in {o.id for o in snap.results[0].offers[10:]}
        assert recorded['observed_at'] >= stamp
    finally:await e.transport.close()


def test_article_and_package_must_both_match_and_index_shape_is_bounded():
    c={'id':'ЦТ00123','name':'Творог 200г'}
    assert matches_article({'title':'Творог 200г','url':'/product/tvorog-tst00123/'},c)
    assert not matches_article({'title':'Творог 400г','url':'/product/tvorog-tst00123/'},c)
    with pytest.raises(ValueError):index_page({'totalHits':2,'products':[c,c]},0,20)
    with pytest.raises(ValueError):index_page({'totalHits':30,'products':candidates()},0,4)
    with pytest.raises(ValueError):index_page({'totalHits':30,'products':[]},10,10)
    assert index_page({'totalHits':30,'products':[]},30,10)['products']==[]


def test_native_alphanumeric_article_does_not_discard_entire_index_page():
    item = {'id':'10J0077073','name':'Молоко М 3,2% 950мл ультрапастеризованное'}
    assert index_page({'totalHits':1,'products':[item]},0,10)['products'] == [item]
    assert matches_article({'title':item['name'],'url':'/product/moloko-10j0077073/'},item)
    assert not matches_article({'title':item['name'],'url':'/product/moloko-10j0077074/'},item)
    with pytest.raises(ValueError):
        index_page({'totalHits':1,'products':[dict(item,id='../10J0077073')]},0,10)


@pytest.mark.asyncio
async def test_empty_first_page_preserves_continuation_in_multichannel():
    state={'source':'dixy','next_offset':10}
    class Reader:
        async def search(self,req):return SourceResult(source='dixy',status='partial',browser_evidence={'pagination':[state]})
    r=await MultiCatalog('dixy',Reader(),None,Reader()).search(SearchRequest(query='творог'))
    assert r.browser_evidence['pagination']==[state]


@pytest.mark.asyncio
@pytest.mark.parametrize('target,selected', [('1',True),('3',False)])
async def test_exact_dixy_probe_does_not_read_adjacent_store(tmp_path,monkeypatch,target,selected):
    (tmp_path/'background-dixy.json').write_text('{"enabled":true}')
    transport=SimpleNamespace(runtime=tmp_path)
    calls=[]

    async def with_worker(self, operation):
        return await operation()

    async def read(self, command):
        calls.append(command)
        if command['action']=='stores':
            return {'items':[
                {'id':'1','geometry':{'coordinates':[TEST_LOCATION.latitude,TEST_LOCATION.longitude]},
                 'properties':{'balloonContentBody':ADDRESS}},
                {'id':'2','geometry':{'coordinates':[TEST_LOCATION.latitude+0.0004,TEST_LOCATION.longitude]},
                 'properties':{'balloonContentBody':'Москва, Тестовая, д. 2'}},
            ]}
        if command['action']=='select':
            assert command['store_id']==target
            return {}
        return {'products':[row(100)]}

    async def index(*args):
        assert selected
        return {'products':candidates(),'offset':0,'limit':10,'total':10,'observed_at':'2026-12-01T10:00:00+00:00'}

    monkeypatch.setattr(DixyNative,'with_worker',with_worker)
    monkeypatch.setattr(DixyNative,'read',read)
    monkeypatch.setattr(Dixy,'_index',index)
    request=SearchRequest(query='творог',location=TEST_LOCATION,sources=['dixy'],dixy_store_id=target,branch_price_only=True)
    result=await Dixy(transport).search(request)
    assert [op['action'] for op in calls]==(['stores','select','search'] if selected else ['stores'])
    if selected:
        assert [o.store.id for o in result.offers]==[target]
    else:
        assert result.error_code=='store_context_unverified' and not result.offers


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['ok', 'blocked', 'changed_total', 'foreground_waiter'])
async def test_dixy_multi_page_job_opens_one_worker_and_keeps_correct_cursor(tmp_path, monkeypatch, scenario):
    e=Engine(tmp_path)
    req = SearchRequest(query='творог', location=TEST_LOCATION)
    store = Store(id='1', name='Дикси', address=ADDRESS,
                  latitude=TEST_LOCATION.latitude, longitude=TEST_LOCATION.longitude)
    state={'source':'dixy','store':store.model_dump(),'sales_channel':'dixy_web_store','query':req.query,
           'offset':0,'next_offset':0,'limit':10,'total_index_hits':3,'product_ids':[],'pages_read':0}
    starts=[]
    offsets=[]
    foreground_tasks=[]
    observed_foreground=[]

    async def foreground():
        async with e.search_lock.priority(0):
            observed_foreground.append(e.catalog_queue.current(req,state)['state']['next_offset'])

    async def with_worker(self, operation, *, ready_timeout):
        starts.append(self)
        try:
            return await operation()
        except NetworkBlocked:
            return SourceResult(source='dixy',status='network_blocked',error_code='access_check')

    async def page(self, _):
        assert self is starts[0]
        offset=self.continuation_state['next_offset']
        offsets.append(offset)
        if scenario=='foreground_waiter' and offset==0:
            foreground_tasks.append(asyncio.create_task(foreground()))
        if scenario=='blocked' and offset==2:
            raise NetworkBlocked('Third page blocked')
        next_state={**state,'offset':offset,'next_offset':offset+1 if offset<2 else None,
                    'product_ids':[str(offset+1)],'unresolved_product_ids':[str(offset+1)],'pages_read':1}
        if scenario=='changed_total' and offset==1:
            next_state['total_index_hits']=4
        return SourceResult(source='dixy',status='partial',stores=[store],
                            browser_evidence={'pagination':[next_state]})

    monkeypatch.setattr(DixyNative,'with_worker',with_worker)
    monkeypatch.setattr(DixyNative,'read_catalog',page)
    try:
        sid=e._save_snapshot(req,[SourceResult(source='dixy',status='partial',
            browser_evidence={'pagination':[state]})])
        result=await more(e,sid,ContinueRequest(source='dixy',store_id='1',max_pages=3,
                                               yield_at_page_boundary=True))
        saved=e.catalog_queue.current(req,state)
        assert len(starts)==1
        if scenario=='changed_total':
            assert offsets==[0,1] and result['status']=='index_restarted'
            assert saved['state']['next_offset']==0 and saved['state']['total_index_hits']==4
            assert saved['status']=='pending' and saved['seen_ids']==[]
            assert saved['unresolved_ids']==['1']
        elif scenario=='foreground_waiter':
            await asyncio.gather(*foreground_tasks)
            assert offsets==[0] and observed_foreground==[1]
            assert result['continuation']['yielded_after_page']
            assert saved['status']=='pending' and saved['state']['next_offset']==1
        else:
            blocked=scenario=='blocked'
            assert offsets==[0,1,2]
            assert result['continuation']['pages_read']==(2 if blocked else 3)
            assert saved['state']['next_offset']==(2 if blocked else None)
            assert saved['status']==('paused' if blocked else 'complete')
    finally:
        await e.transport.close()


@pytest.mark.asyncio
async def test_http_capabilities_and_continuation_sources_agree(tmp_path):
    from fastapi import FastAPI
    from grocery.shopping_api import install
    from grocery.jobs import SearchJobs
    e=Engine(tmp_path);app=FastAPI();jobs=SearchJobs(e.search);install(app,e,jobs)
    sid=e._save_snapshot(SearchRequest(query='творог'),[])
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as c:
            caps=(await c.get('/api/shopping-capabilities')).json()
            pages=(await c.get('/api/search/'+sid+'/continuations')).json()
            assert 'dixy' in pages['supported_sources']==caps['pagination']
            assert 'perekrestok' in caps['review_texts']
            assert 'pyaterochka' in caps['review_texts_when_published']
    finally:await jobs.close();await e.transport.close()
