import json
from copy import deepcopy
from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI
from grocery.engine import Engine
from grocery.field_feedback import FieldFeedback,FieldReport,route_item_issue,route_store_issues,shelf_assessment
from grocery.models import SearchRequest,now
from grocery.list_workflow import install,route_lists
from grocery.ranking import rank
from grocery.magnit_scan import validated_page,active_promotion
from grocery.selected_refresh import read_magnit
from tests.test_shopping_workflow import item
from tests.test_shopping_workflow import snapshot


def test_human_report_survives_fetch_and_is_exact_store_channel(tmp_path):
    f=FieldFeedback(tmp_path);o=item();o.regular_price_rub=100
    report=FieldReport(event_id='visit-test-1',kind='not_found')
    a=f.record(o,report);assert a['blocks_recommendation']
    assert f.record(o,report)['version']==a['version']
    newer=o.model_copy(deep=True);newer.observed_at=now();newer.stock=20;newer.availability='confirmed'
    f.decorate([newer]);assert rank([newer],SearchRequest(query='кола'))['matched_offers']==0
    other=o.model_copy(deep=True);other.store.id='different'
    assert f.for_offer(other) is None
    other=o.model_copy(update={'sales_channel':'edadeal'})
    assert f.for_offer(other) is None
    with pytest.raises(ValueError):f.record(o,FieldReport(event_id='stale-resolve',kind='found'))
    b=f.record(o,FieldReport(event_id='question-1',kind='shelf_price_question',expected_version=a['version']))
    c=f.record(o,FieldReport(event_id='found-again',kind='found',expected_version=b['version']))
    assert not c['stock_issue'] and c['price_issue'] and c['blocks_recommendation']
    d=f.record(o,FieldReport(event_id='checkout-1',kind='checkout_match',expected_version=c['version']))
    assert not d['blocks_recommendation']


@pytest.mark.asyncio
async def test_route_skips_disputed_and_low_stock_only_visits():
    rows=[]
    for i in range(2):
        o=item(code=str(i));o.stock=1;o.regular_price_rub=100
        rows.append({'id':str(i),'offer':o.model_dump(),'selected':True,'quantity':1,'price_fresh':True,'observation':{'discount_confirmed':True}})
    rows[0]['field_feedback']={'blocks_recommendation':True}
    r=await route_lists({'items':rows,'version':1})
    assert not r['plans']
    assert {x['reason'] for x in r['skipped']}=={'shopper_report_unresolved','only_low_catalog_stock'}
    assert rows[0]['selected']


def test_route_uses_recent_branch_failures_without_blocking_a_found_item(tmp_path):
    from datetime import datetime, timedelta, timezone
    feedback = FieldFeedback(tmp_path)
    findings = [(item(code='same').model_copy(update={'id':str(i)}), 'not_found') for i in range(3)]
    found = item(code='same').model_copy(update={'id':'found'})
    findings.append((found,'found'))
    for offer, kind in findings:
        feedback.record(offer, FieldReport(event_id='visit-found-'+offer.id, kind=kind))
    states = feedback.states()
    now = datetime.now(timezone.utc)
    affected = route_store_issues(states, now)
    candidate = item(code='same').model_copy(update={'id':'new'})
    peer = item(code='other').model_copy(update={'id':'new'})
    assert route_item_issue(candidate, None, affected, now) == 'store_shelf_discrepancies'
    assert not route_item_issue(peer, None, affected, now)
    assert not route_item_issue(found, feedback.for_offer(found, states), affected, now)
    later = now + timedelta(days=2)
    assert not route_store_issues(states, later)
    offer, _ = findings[0]
    assert route_item_issue(offer, feedback.for_offer(offer, states), set(), later) == 'shopper_report_unresolved'


@pytest.mark.asyncio
async def test_report_endpoint_preserves_choices_and_invalidates_old_route(tmp_path):
    e=Engine(tmp_path);app=FastAPI();install(app,e)
    o=item().model_dump()
    e.shopping.write('lists','test',{'id':'test','name':'Test','request':SearchRequest(query='кола').model_dump(),
        'items':[{'id':'i','offer':o,'selected':True,'purchased':False,'quantity':2}],
        'route':{'plans':[{'stops':[{'items':[{'id':'i'}]}]}]}})
    before=e.shopping.read('lists','test')
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://local') as c:
            r=await c.post('/api/lists/test/items/i/field-report',json={'event_id':'browser-click-1','kind':'not_found'})
            assert r.status_code==200,r.text
            d=r.json()['list'];assert d['route_blocked_by_feedback'] and not d['items'][0]['recommendation_eligible']
            assert e.shopping.read('lists','test')['items']==before['items']
            r=await c.post('/api/lists/test/items/i/field-report',json={'event_id':'browser-click-2','kind':'found'})
            assert r.status_code==409
    finally:await e.transport.close()


def test_paging_rejects_wrong_store_repeats_and_false_end():
    d={'items':[{'id':'123','storeCode':'a','catalogType':'1'}],'pagination':{'offset':0,'hasMore':True,'nextOffset':1,'totalCount':4}}
    assert validated_page(d,'a',0,set())[1:]==(1,4)
    for code,offset,seen in [('b',0,set()),('a',40,set()),('a',0,{'123'})]:
        with pytest.raises(ValueError):validated_page(d,code,offset,seen)
    d['pagination']['hasMore']=False
    with pytest.raises(ValueError):validated_page(d,'a',0,set())
    assert not active_promotion({'price':50,'promotion':{'isPromotion':False,'oldPrice':100}})
    assert not active_promotion({'price':50,'promotion':{'isPromotion':True,'oldPrice':100,'endDate':'2000-01-01T00:00:00Z'}})


def test_magnit_short_window_resumes_without_skipping_next_visible_items():
    rows = [{'id': str(n), 'storeCode': 'a', 'catalogType': '1'} for n in range(38)]
    data = {'items': rows, 'pagination': {'offset': 0, 'limit': 40, 'hasMore': True,
            'nextOffset': 42, 'totalCount': 2397}}
    assert validated_page(data, 'a', 0, set()) == (rows, 40, 2397)
    data['pagination']['nextOffset'] = 122
    with pytest.raises(ValueError, match='invalid_continuation'):
        validated_page(data, 'a', 0, set())
    data['pagination'].update(offset=2360, hasMore=False, nextOffset=None)
    data['items'] = rows[:36]
    assert validated_page(data, 'a', 2360, set())[1:] == (None, 2397)


@pytest.mark.asyncio
async def test_magnit_resume_refuses_a_page_repeated_across_jobs(tmp_path, monkeypatch):
    from grocery.catalog_progress import CatalogProgress
    from grocery.magnit_scan import scan_magnit
    from grocery.promotion_scan import PromotionScanRequest
    from grocery.providers import Magnit
    from grocery.deal_watch import Ledger, advance_promotion
    from grocery.models import Store

    store = Store(id='773579',name='Магнит',address='Москва, Сиреневый, 1 к5',
                  latitude=55.807,longitude=37.757)
    record = store.model_dump()
    ids = list(map(str,range(40)))
    CatalogProgress(tmp_path).record('magnit',record,'magnit_in_store','',ids,next_offset=40,total=100)
    async def stores(self,req):
        return [{'externalId':{'storeCode':store.id},'address':store.address,'storeTypeV2':'MM',
                 'coordinates':{'latitude':store.latitude,'longitude':store.longitude}}],False
    async def post(self,path,body):
        assert body['pagination']['offset']==40
        return {'items':[{'id':i,'storeCode':store.id,'catalogType':'1'} for i in ids],
                'pagination':{'offset':40,'hasMore':True,'nextOffset':80,'totalCount':100}}
    monkeypatch.setattr(Magnit,'store_payload',stores)
    monkeypatch.setattr(Magnit,'post',post)
    e=Engine(tmp_path)
    try:
        req=PromotionScanRequest(source='magnit',store_ids=[store.id],page_offset=40)
        report=await scan_magnit(e,req)
        assert report['branches'][0]['scan']['stop_reason']=='repeated_page'
        assert CatalogProgress(tmp_path).rows()[0]['unique_products_read']==40
        ledger=Ledger(tmp_path)
        advance_promotion(ledger,req.model_dump(),report)
        assert ledger.scan_position('magnit')['pages'][0]['offset']==0
    finally:
        await e.transport.close()


@pytest.mark.asyncio
async def test_magnit_breadth_skips_paused_store_without_consuming_a_branch_slot(tmp_path, monkeypatch):
    from grocery.magnit_scan import scan_magnit
    from grocery.promotion_scan import PromotionScanRequest
    from grocery.providers import Magnit

    async def stores(self,req):
        rows = [{'externalId':{'storeCode':str(i)},'address':f'Москва, Амурская, {i}','storeTypeV2':'MM',
                 'coordinates':{'latitude':55.80835+i/10000,'longitude':37.76009}}
                for i in range(1,4)]
        return rows,False

    async def post(self,path,body):
        assert body['storeCode'] == '2'
        return {'items':[],'pagination':{'offset':0,'hasMore':False,'totalCount':0}}

    monkeypatch.setattr(Magnit,'store_payload',stores)
    monkeypatch.setattr(Magnit,'post',post)
    e = Engine(tmp_path)
    try:
        report = await scan_magnit(e,PromotionScanRequest(source='magnit',skip_store_ids=['1'],max_stores=1))
        assert [branch['store_id'] for branch in report['branches']] == ['2']
        assert report['next_store_offset'] == 2
    finally:
        await e.transport.close()


@pytest.mark.asyncio
async def test_catalog_scan_offer_can_be_exactly_refreshed_without_fake_evidence():
    o=item(code='773579');o.id='123';o.sales_channel='magnit_in_store'
    o.evidence_urls=['https://magnit.ru/webgate/v2/goods/search']
    o.metrics['catalog_read']={'store_type':'1','detail_checked':False}
    class Transport:
        async def json(self,url,params):
            assert url.endswith('/goods/123/stores/773579') and params=={'storetype':'1','catalogtype':'1'}
            return {'id':'123','storeCode':'773579','name':o.name,'price':2999,'quantity':5,'promotion':{'oldPrice':5999}}
    result=await read_magnit(Transport(),o)
    assert result.price_rub==29.99


@pytest.mark.asyncio
async def test_existing_snapshot_and_wishlist_follow_new_field_report(tmp_path):
    from grocery.shopping import raw_eligible
    from grocery.wishlist import Wishlist
    e=Engine(tmp_path);o=item();o.regular_price_rub=100
    try:
        sid,_=snapshot(e,[o]);f=FieldFeedback(tmp_path)
        f.record(o,FieldReport(event_id='late-field-visit',kind='not_found'))
        assert raw_eligible(e._get_snapshot(sid))==[]
        assert e.get_search_catalog_prices(sid)['offers'][0]['metrics']['field_feedback']['blocks_recommendation']
        before=e.get_search_result(sid)
        assert before['shopper_reports'][0]['report']['stock_issue']['kind']=='not_found'
    finally:await e.transport.close()
