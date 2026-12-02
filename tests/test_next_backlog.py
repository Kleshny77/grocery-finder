from datetime import datetime,timezone,timedelta
from types import SimpleNamespace
import json,time
import pytest
from grocery.catalog_progress import CatalogProgress,queue_priority
from grocery.field_feedback import FieldFeedback,FieldReport
from grocery.receipts import Receipt,Receipts
from grocery.trip_tools import package_info,fallback
from grocery.deal_watch import Ledger
from grocery.engine import Engine
from grocery.models import SearchRequest
from grocery.shopping_api import EditList
from tests.test_shopping_workflow import item
from fastapi import FastAPI
import httpx
from grocery.list_workflow import install,route_lists


def test_image_binding_rejects_another_sku_flavor_or_pack():
    from grocery.product_media import photo_binding
    o=item().model_copy(update={'source':'magnit','name':'Творог Ваниль 180 г','amount':180,'amount_unit':'g'})
    image='https://images-foodtech.magnit.ru/test.webp'
    assert photo_binding(o,o.id,o.name,[image],None)['images']==[image]
    assert photo_binding(o,'another',o.name,[image],None) is None
    assert photo_binding(o,o.id,'Творог Вишня 180 г',[image],None) is None
    assert photo_binding(o,o.id,'Творог Ваниль 300 г',[image],None) is None


def test_nutrition_rates_use_conditional_price_and_declared_units():
    from grocery.list_workflow import nutrition_summary
    from grocery.models import Nutrition
    o=item().model_copy(update={'amount':200,'amount_unit':'g','nutrition':Nutrition(basis='100g',protein=16)})
    result=nutrition_summary(o,unit_rub=64)
    assert result['price_per_g_protein_rub']==2 and result['price_per_ml_rub'] is None
    o.amount_unit='ml'
    result=nutrition_summary(o,unit_rub=64)
    assert result['price_per_g_protein_rub'] is None and result['price_per_ml_rub']==.32


@pytest.mark.asyncio
async def test_import_offline_choices_skips_newer_mac_marks_and_applies_other_rows(tmp_path):
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install as shopping_routes
    engine=Engine(tmp_path)
    app=FastAPI()
    shopping_routes(app,engine,SearchJobs(engine.search))
    entry={'offer':item().model_dump(),'quantity':1,'purchased':False,'selected':True}
    engine.shopping.write('lists','walk',{'id':'walk','name':'Список','items':[
        {**entry,'id':'newer','version':2,'selected':False},
        {**entry,'id':'unchanged','version':0},
    ]})
    payload={'format':'grocery-choices-v1','list_id':'walk','changes':{
        'newer':{'version':1,'fields':{'selected':True}},
        'unchanged':{'version':0,'fields':{'quantity':3}},
    }}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            path='/api/shopping-lists/walk/import-choices'
            result=(await c.post(path,json=payload)).raise_for_status().json()
            assert result['applied']==['unchanged'] and result['skipped']=={'newer':'newer_choice_on_mac'}
            again=(await c.post(path,json=payload)).raise_for_status().json()
            assert again['unchanged']==['unchanged'] and again['applied']==[]
        rows=engine.shopping.read('lists','walk')['items']
        assert not rows[0]['selected'] and rows[0]['version']==2 and rows[1]['quantity']==3
    finally:
        await engine.transport.close()


def test_progress_does_not_count_a_tail_as_full_and_resets_day(tmp_path,monkeypatch):
    clock=[time.time()];monkeypatch.setattr('grocery.catalog_progress.time.time',lambda:clock[0])
    p=CatalogProgress(tmp_path);store=item().store.model_dump()
    p.record('magnit',store,'in_store','',['3','4'],offset=2,total=4,complete=True)
    r=p.rows()[0];assert r['percent'] is None and not r['complete']
    clock[0]+=86400
    p.record('magnit',store,'in_store','',['1','2'],offset=0,total=4,next_offset=2,elapsed=2)
    r=p.rows()[0];assert r['unique_products_read']==2 and r['percent']==50
    p.record('magnit',store,'in_store','',['3','4'],offset=2,total=4,complete=True)
    assert p.rows()[0]['complete'] and p.rows()[0]['percent']==100
    # A different query/channel is never merged into the same pass.
    p.record('magnit',store,'pickup','кола',['1'],total=None)
    assert len(p.rows())==2


def test_queue_priority_uses_wishes_but_age_prevents_starvation():
    a={'source':'magnit','last_attempt':time.time(),'state':{'store':{'id':'a','distance_m':200}}}
    b={'source':'magnit','last_attempt':time.time()-86400,'state':{'store':{'id':'b','distance_m':2000}}}
    assert queue_priority(a,{('magnit','a')})>queue_priority(a)
    assert queue_priority(b)>queue_priority(a,{('magnit','a')})


def receipt(o,when,**changes):
    return Receipt.model_validate({'fiscal_drive':'1234567890123456','fiscal_document':'1','fiscal_sign':'1234','source':o['source'],
        'store_id':o['store']['id'],'address':o['store']['address'],'purchased_at':when.isoformat(),
        'lines':[{'name':o['name'],'sku':o['id'],'quantity':2,'total_paid_rub':140}], 'total_paid_rub':140,**changes})


def test_receipt_is_idempotent_and_old_purchase_does_not_clear_new_problem(tmp_path):
    o=item().model_dump();now=datetime.now(timezone.utc);o['observed_at']=(now-timedelta(days=2)).isoformat()
    f=FieldFeedback(tmp_path);f.record(o,FieldReport(event_id='today-missing',kind='not_found',occurred_at=now))
    r=receipt(o,now-timedelta(days=1));store=Receipts(tmp_path)
    a=store.reconcile(r,[{'offer':o}]);b=store.reconcile(r,[{'offer':o}])
    assert a==b and a['lines'][0]['status']=='matched'
    assert f.for_offer(o)['stock_issue']['event_id']=='today-missing'
    assert not a['prime_write_performed']
    assert store.reconcile(receipt(o,now-timedelta(days=1),fiscal_document='2',address='Москва другая улица 2'),[{'offer':o}])['lines'][0]['status']=='not_matched'
    with pytest.raises(ValueError):receipt(o,now,total_paid_rub=100)


def test_receipt_uses_route_quote_for_paid_quantity_and_requires_card_evidence(tmp_path):
    t=datetime.now(timezone.utc)
    original=item().model_dump()
    original.update(observed_at=(t-timedelta(hours=3)).isoformat(),
                    price_rub=79.99,quantity_promotion={'minimum_quantity':2,'price_rub':69.99,'requires_loyalty':True})
    later={**original,'price_rub':95,'quantity_promotion':None,'observed_at':(t-timedelta(minutes=2)).isoformat()}
    items=[{'id':'one','offer':original,'quantity':2,'recommended_at':(t-timedelta(hours=1)).isoformat()},
           {'id':'one','offer':later}]
    r=receipt(original,t,lines=[{'name':original['name'],'sku':original['id'],'quantity':2,
                                  'total_paid_rub':'139.98'}],total_paid_rub='139.98')
    result=Receipts(tmp_path).reconcile(r,items,list_id='walk')['lines'][0]
    assert result['status']=='matched' and result['recommended_price_rub']==69.99
    assert result['recommended_terms']['quantity_offer_applies']
    r=receipt(original,t,fiscal_document='2',lines=[{'name':original['name'],'sku':original['id'],'quantity':2,
                                                     'total_paid_rub':'159.98'}],total_paid_rub='159.98')
    result=Receipts(tmp_path).reconcile(r,items,list_id='walk')['lines'][0]
    assert result['status']=='terms_unconfirmed'
    assert not FieldFeedback(tmp_path).for_offer(original)['blocks_recommendation']


def test_receipt_combines_separate_lines_of_the_same_multibuy(tmp_path):
    t=datetime.now(timezone.utc)
    o=item().model_copy(update={'observed_at':(t-timedelta(hours=2)).isoformat()}).model_dump()
    o.update(price_rub=79.99,quantity_promotion={'minimum_quantity':2,'price_rub':69.99,'requires_loyalty':False})
    r=receipt(o,t,lines=[{'name':o['name'],'sku':o['id'],'quantity':1,'total_paid_rub':'69.99'},
                        {'name':o['name'],'quantity':1,'total_paid_rub':'69.99'}],total_paid_rub='139.98')
    store=Receipts(tmp_path)
    saved=store.reconcile(r,[{'id':'one','offer':o}],list_id='walk')
    assert saved['lines'][0]['status']=='related_line_pending'
    assert FieldFeedback(tmp_path).for_offer(o) is None
    resolved=store.resolve('walk',saved['receipt_id'],1,0)
    assert all(line['status']=='matched' and line['checked_quantity']==2 for line in resolved['lines'])
    assert store.reconcile(r,[{'id':'one','offer':o}],list_id='walk')==resolved
    assert FieldFeedback(tmp_path).for_offer(o)['last_report']['paid_price_rub']==69.99


def test_receipt_name_only_waits_for_explicit_choice_and_import_stays_idempotent(tmp_path):
    t=datetime.now(timezone.utc)
    original=item().model_copy(update={'observed_at':(t-timedelta(hours=2)).isoformat()}).model_dump()
    data=receipt(original,t,lines=[{'name':original['name'],'quantity':2,'total_paid_rub':140}])
    store=Receipts(tmp_path)
    args=[{'id':'one','offer':original}]
    initial=store.reconcile(data,args,list_id='walk')
    assert initial['lines'][0]['status']=='needs_confirmation'
    assert FieldFeedback(tmp_path).for_offer(original) is None
    resolved=store.resolve('walk',initial['receipt_id'],0,0)
    assert resolved['lines'][0]['status']=='matched'
    assert store.reconcile(data,args,list_id='walk')==resolved
    assert store.resolve('walk',initial['receipt_id'],0,0)==resolved
    assert len(FieldFeedback(tmp_path).states())==1


@pytest.mark.asyncio
async def test_route_review_distinguishes_skipped_stops_from_a_confirmed_purchase(tmp_path):
    engine=Engine(tmp_path)
    app=FastAPI()
    install(app,engine)
    t=datetime.now(timezone.utc)
    o=item().model_copy(update={'observed_at':(t-timedelta(hours=2)).isoformat()}).model_dump()
    entry={'id':'one','offer':o,'quantity':2}
    route={'calculated_at':(t-timedelta(hours=1)).isoformat(),'plans':[{
        'status':'ok','stops':[{'source':o['source'],'store':o['store'],'items':[entry]}]}]}
    engine.shopping.write('lists','walk',{'id':'walk','name':'Список','items':[entry],'route':route,'route_stale':True,
                                        'request':SearchRequest(query='Творог').model_dump()})
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            path='/api/lists/walk'
            view=(await c.get(path)).raise_for_status().json()
            assert view['visit_review']['stops'][0]['outcome']=='unreported'
            mark={'source':o['source'],'store_id':o['store']['id'],
                  'route_calculated_at':route['calculated_at'],'kind':'not_visited'}
            view=(await c.post(path+'/visits',json=mark)).raise_for_status().json()
            assert view['visit_review']['stops'][0]['outcome']=='not_visited'
            result=(await c.post(path+'/receipts',json=receipt(o,t).model_dump(mode='json'))).raise_for_status().json()
            assert result['lines'][0]['status']=='matched'
            view=(await c.get(path)).raise_for_status().json()
            assert view['visit_review']['stops'][0]['outcome']=='visited'
            assert view['visit_review']['counts']['checkout_matches']==1
            assert len(view['receipts'])==1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_priority_edit_preserves_wishes_and_uses_versions(tmp_path):
    e=Engine(tmp_path)
    try:
        e.shopping.write('lists','one',{'id':'one','name':'test','items':[{'id':'a','offer':item().model_dump(),'selected':True,'purchased':False,'quantity':2}]})
        d=e.shopping.edit_list('one',EditList(priorities={'a':3},versions={'a':0}))
        assert d['items'][0]['priority']==3 and d['items'][0]['selected'] and d['items'][0]['quantity']==2
        with pytest.raises(ValueError):e.shopping.edit_list('one',EditList(priorities={'a':1},versions={'a':0}))
    finally:await e.transport.close()


def test_delivery_check_survives_restart_and_showing_is_not_reading(tmp_path):
    l=Ledger(tmp_path);event=l.delivery_test();assert l.pending()['delivery_checks']
    l.presented([event['event_id']]);l=Ledger(tmp_path)
    assert l.pending()['delivery_checks'][0]['delivery_state']=='presented_unread'
    l.acknowledge([event['event_id']]);assert not Ledger(tmp_path).pending()['delivery_checks']
    l.delivery_test();assert not l.pending()['delivery_checks']


def test_package_never_invents_barcode_or_exact_shelf():
    o=item();o.gtin='4006381333931';o.gtin_verified=True
    assert package_info(o)['barcode']==o.gtin
    o.gtin='4006381333932';assert package_info(o)['barcode'] is None
    assert 'полки неизвестно' in package_info(o)['department_basis']


@pytest.mark.asyncio
async def test_fallback_is_bounded_and_never_mutates_original(tmp_path,monkeypatch):
    e=Engine(tmp_path);a=item(code='a');a.id='123';a.sales_channel='magnit_in_store'
    b=a.model_copy(deep=True);b.store=item(code='b').store;b.evidence_urls=['https://magnit.ru/webgate/v2/goods/9/stores/b?storetype=1&catalogtype=1']
    data={'request':SearchRequest(query='кола').model_dump(),'items':[{'id':'a','offer':a.model_dump()},{'id':'b','offer':b.model_dump()}]}
    before=json.dumps(data)
    async def refresh(engine,items,request,**kwargs):
        assert len(items)==1 and items[0].id=='123' and items[0].store.id=='b'
        return {'items':[{'status':'unconfirmed','current':None}]}
    monkeypatch.setattr('grocery.trip_tools.refresh',refresh)
    try:
        r=await fallback(e,data,'a');assert r['checked_stores']==1 and not r['options'] and json.dumps(data)==before
    finally:await e.transport.close()


@pytest.mark.asyncio
async def test_async_fallback_endpoint_has_request_budgets(tmp_path,monkeypatch):
    e=Engine(tmp_path);app=FastAPI();install(app,e)
    e.shopping.write('lists','one',{'id':'one','name':'test','request':SearchRequest(query='кола').model_dump(),
        'items':[{'id':'a','offer':item().model_dump(),'selected':True,'quantity':1}]})
    async def fake(*args):return {'status':'complete','options':[]}
    monkeypatch.setattr('grocery.trip_tools.fallback',fake)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://local') as c:
            r=(await c.post('/api/lists/one/items/a/fallback')).json()
            while r['status']=='running':r=(await c.get('/api/fallback-jobs/'+r['job_id'])).json()
            assert r['status']=='complete' and r['request_budget']['limit']==30
    finally:await e.transport.close()


@pytest.mark.asyncio
async def test_route_prioritizes_wish_over_crossed_out_discount():
    rows=[]
    for i in range(2):
        o=item(code=str(i));o.regular_price_rub=10000 if i else 100
        rows.append({'id':str(i),'offer':o.model_dump(),'priority':3 if i==0 else 1,'selected':True,'quantity':1,'price_fresh':True,'observation':{'discount_confirmed':True},'saving_rub':o.regular_price_rub-o.price_rub})
    def response(r):return httpx.Response(200,json={'code':'Ok','distances':[[0,300,300],[300,0,1000],[300,1000,0]],'durations':[[0,200,200],[200,0,600],[200,600,0]]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as c:
        r=await route_lists({'items':rows,'version':0},max_distance_m=700,client=c)
    assert r['plans'][0]['stops'][0]['items'][0]['id']=='0'
    assert r['plans'][0]['known_market_saving_rub'] is None
    assert r['plans'][0]['stops'][0]['extra_distance_m']==600


def test_progress_restart_does_not_mix_prior_pages_and_reports_daily_limit(tmp_path):
    p=CatalogProgress(tmp_path);store=item().store.model_dump()
    p.record('magnit',store,'in_store','',map(str,range(40)),offset=0,total=6000,next_offset=40,elapsed=1)
    assert p.rows()[0]['minimum_daily_slots']==8
    p.record('magnit',store,'in_store','',['new'],offset=0,total=6000,next_offset=1)
    assert p.rows()[0]['unique_products_read']==1
    p.record('magnit',store,'in_store','',['new'],offset=1,total=6000,complete=True)
    assert not p.rows()[0]['complete']


def test_not_seen_does_not_acknowledge_or_become_delivered(tmp_path):
    l=Ledger(tmp_path);e=l.delivery_test();l.not_seen([e['event_id']]);l.presented([e['event_id']])
    assert Ledger(tmp_path).pending()['delivery_checks'][0]['delivery_state']=='user_reported_not_seen'


@pytest.mark.asyncio
@pytest.mark.parametrize('store_type',['3','16'])
async def test_selected_magnit_accepts_verified_native_formats(tmp_path,store_type):
    from grocery.selected_refresh import read_magnit
    o=item();o.id='123';o.sales_channel='magnit_in_store';o.evidence_urls=[f'https://magnit.ru/webgate/v2/goods/123/stores/{o.store.id}?storetype={store_type}&catalogtype=1']
    calls=[]
    async def get(url,params):
        calls.append(params)
        return {'storeCode':o.store.id,'id':123,'name':o.name,'price':7000,'quantity':10}
    r=await read_magnit(SimpleNamespace(json=get),o)
    assert calls[0]['storetype']==store_type and r.price_rub==70 and r.store.id==o.store.id


def test_receipt_rejects_conflicting_verified_barcode():
    from grocery.receipts import exact_line,ReceiptLine
    o=item().model_dump();o.update(gtin='4006381333931',gtin_verified=True)
    line=ReceiptLine(name=o['name'],sku=o['id'],gtin='4600000000000',quantity=1,total_paid_rub=70)
    assert not exact_line(line,o)


@pytest.mark.asyncio
@pytest.mark.parametrize('age,expected',[(30,100),(3600,None)])
async def test_route_market_saving_requires_fresh_alternative(age,expected):
    o=item();peer={'source':'dixy','price_rub':o.price_rub+100,'observed_at':(datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat()}
    row={'id':'one','offer':o.model_dump(),'selected':True,'quantity':1,'price_fresh':True,'observation':{'discount_confirmed':True},
         'market':{'status':'matched','other_chain_min_rub':o.price_rub+100,'cheapest_alternative':peer}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'code':'Ok','distances':[[0,200],[200,0]]}))) as c:
        r=await route_lists({'items':[row],'version':0},client=c)
    assert r['plans'][0]['known_market_saving_rub']==expected
