import asyncio
from pathlib import Path
import json
from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI
from grocery.engine import Engine
from grocery.models import SearchRequest
from grocery.list_workflow import route_lists,comparison,nutrition_summary,install
from grocery.shopping_api import install as shopping
from grocery.jobs import SearchJobs
from grocery.field_feedback import FieldReport
from grocery.route_validation import check_magnit
from tests.test_shopping_workflow import item


def test_other_branch_is_alternative_not_price_change():
    a=item(code='a',price=29);b=item(code='b',price=159)
    d=comparison(a.model_dump(),b.model_dump())
    assert d['relation']=='other_store' and d['price_change_rub'] is None
    assert d['alternative_price_rub']==159
    b.store=a.store
    assert comparison(a.model_dump(),b.model_dump())['price_change_rub']==130


@pytest.mark.asyncio
async def test_route_uses_actual_walking_and_excludes_purchased_no_discount():
    rows=[]
    for i in range(4):
        o=item(code=str(i),price=50);o.regular_price_rub=100
        rows.append({'id':str(i),'offer':o.model_dump(),'selected':True,'quantity':1,'price_fresh':True,'observation':{'discount_confirmed':True},'saving_rub':50})
    rows[2]['purchased']=True;rows[3]['observation']['discount_confirmed']=False
    calls=[]
    def response(r):
        calls.append(r);return httpx.Response(200,json={'code':'Ok','distances':[[0,100,300],[100,0,250],[300,250,0]],'durations':[[0,80,240],[80,0,200],[240,200,0]]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        r=await route_lists({'items':rows,'version':7},client=client)
    assert len(calls)==1 and r['plans'][0]['distance_m']==650
    assert r['plans'][0]['item_count']==2 and r['plans'][0]['total_rub']==100
    assert all(s['opening_status']=='unknown' for s in r['plans'][0]['stops'])
    assert r['skipped'][0]['reason']=='no_discount'


@pytest.mark.asyncio
async def test_route_marks_store_with_distant_pedestrian_snap_as_optional():
    rows = []
    for code in ('good', 'bad'):
        offer = item(code=code,price=50)
        offer.regular_price_rub = 100
        rows.append({'id':code,'offer':offer.model_dump(),'quantity':1,'price_fresh':True,
                     'observation':{'discount_confirmed':True}})
    def response(_):
        return httpx.Response(200,json={'code':'Ok','distances':[[0,100,300],[100,0,250],[300,250,0]],
            'sources':[{'distance':10},{'distance':15},{'distance':9}],
            'destinations':[{'distance':11},{'distance':16},{'distance':240}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        result=await route_lists({'items':rows,'version':1},client=client)
    assert result['plans'][0]['item_count']==1
    assert result['plans'][0]['stops'][0]['approach_snap_m']==16
    assert result['optional_stops'][0]['reason']=='pedestrian_approach_unverified'
    assert result['skipped']==[{'id':'bad','name':rows[1]['offer']['name'],
                                'reason':'pedestrian_approach_unverified'}]


@pytest.mark.asyncio
async def test_x5_variants_require_exact_same_source_branch_brand_kind_and_pack(monkeypatch):
    from grocery.background_x5 import BackgroundX5
    from grocery.normalize import finalize_offer
    from grocery.trip_tools import same_branch_variants
    original = item(code='37PB',source='pyaterochka')
    original.id='1111'
    original.name='Йогурт ТестБренд с клубникой 140 г'
    original.amount = None
    finalize_offer(original)
    assert original.amount==140

    class Reader:
        catalog_base = 'https://example.test/api'
        async def get(self, url, **params):
            assert '/stores/37PB/search' in url
            assert params['q']=='ТестБренд'
            return {'storeCode':'37PB','items':[
                {'plu':'1112','name':'Йогурт ТестБренд с вишней 140 г'},
                {'plu':'1113','name':'Сырок ТестБренд с вишней 140 г'},
                {'plu':'1114','name':'Йогурт ТестБренд 200 г'},
                {'plu':'1115','name':'Йогурт ТестБренд с бананом 140 г','storeCode':'99ZZ'}]}
    async def operation(self,request,callback):
        assert request.pyaterochka_store=='37PB'
        return await callback(Reader())
    reads = []
    async def detail(reader,old,request,branches):
        reads.append(old.id)
        return old.model_copy(update={'availability':'confirmed','price_rub':49.0,
            'metrics':{'x5_variant':{'brand':'ТестБренд','kind':'сырок' if old.id=='1113' else 'йогурт',
                                    'taste':'вишня'}}})
    monkeypatch.setattr(BackgroundX5,'operation',operation)
    monkeypatch.setattr('grocery.selected_refresh.read_x5',detail)
    result = await same_branch_variants(SimpleNamespace(),original,
                                        SimpleNamespace(for_offer=lambda *args:None),{})
    assert reads==['1111','1112','1113']
    assert [row['offer']['id'] for row in result]==['1112']
    assert result[0]['offer']['price_rub']==49 and result[0]['taste']=='вишня'


@pytest.mark.asyncio
async def test_saved_views_and_portable_export_do_not_change_choices(tmp_path):
    e=Engine(tmp_path);app=FastAPI();shopping(app,e,SearchJobs(e.search));install(app,e)
    o=item().model_dump()
    e.shopping.write('lists','one',{'id':'one','name':'Покупки','request':SearchRequest(query='кола').model_dump(),
        'items':[{'id':'one','offer':o,'quantity':1,'selected':True,'purchased':True}]})
    before=e.shopping.read('lists','one')
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://local') as c:
            for path in ['/api/lists/one','/lists/one','/api/lists/one/export']:
                r=await c.get(path);assert r.status_code==200
            assert 'window.EXPORTED_DATA=' in r.text and 'grocery-choices-v1' in r.text
        assert e.shopping.read('lists','one')==before
    finally:await e.transport.close()


def test_nutrition_never_invents_density_or_missing_fiber():
    o=item();o.nutrition.basis='100g';o.nutrition.kcal=30;o.nutrition.protein=5
    r=nutrition_summary(o)
    assert r['package_kcal'] is None and r['price_per_10g_protein_rub'] is None and r['fiber_status']=='unknown'


def test_magnit_route_distinguishes_catalog_agreement_and_conflict():
    offer=item(code='707942',price=22.99).model_copy(update={
        'id':'1000580196','sales_channel':'magnit_in_store','regular_price_rub':74.99,'stock':8})
    row={'id':offer.id,'storeCode':offer.store.id,'name':offer.name,
         'price':2299,'quantity':8,'promotion':{'oldPrice':7499}}
    assert check_magnit(offer,offer,None,'1',1)['reason']=='catalog_not_reproduced'
    assert check_magnit(offer,offer,{**row,'price':5999},'1',1)['reason']=='catalog_conflict'
    assert check_magnit(offer,offer,{**row,'quantity':0},'1',1)['reason']=='catalog_insufficient_stock'
    assert check_magnit(offer,offer,row,'1',1)['shelf_verified'] is False


@pytest.mark.asyncio
async def test_in_store_route_excludes_legacy_pickup_and_invalidates_export(tmp_path,monkeypatch):
    from grocery import list_workflow
    app=FastAPI();engine=Engine(tmp_path);install(app,engine)
    rows=[item(source='dixy',price=49).model_copy(update={'stock':8}),item(source='magnolia',price=59),
          item(source='lenta',price=69).model_copy(update={'sales_channel':'lenta_online_pickup'}),
          item(source='pyaterochka',price=79).model_copy(update={'sales_channel':'edadeal'})]
    chosen=[]
    for offer in rows:
        offer.regular_price_rub=100
        chosen.append({'id':offer.source,'offer':offer.model_dump(),'quantity':1,'selected':True})
    engine.shopping.write('lists','route',{'id':'route','name':'Покупки','request':SearchRequest(query='кола').model_dump(),'items':chosen})
    calculate=list_workflow.route_lists
    def matrix(_):
        return httpx.Response(200,json={'code':'Ok','distances':[[0,100],[100,0]],'durations':[[0,80],[80,0]]})
    async def route(data,**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(matrix)) as client:
            return await calculate(data,client=client,**kwargs)
    monkeypatch.setattr(list_workflow,'route_lists',route)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://local') as client:
            r=await client.post('/api/lists/route/walk',json={})
            assert r.status_code==200,r.text
            result=r.json()
            assert result['purchase_mode']=='in_store'
            assert {x['id'] for x in result['skipped']}=={'magnolia','lenta','pyaterochka'}
            assert result['plans'][0]['total_rub']==49
            detail=(await client.get('/api/lists/route')).json()
            assert detail['version']==result['list_version'] and not detail.get('route_stale')
            export=(await client.get('/api/lists/route/export')).text
            assert '"items": [{"id": "dixy"}]' in export
            r=await client.post('/api/lists/route/items/dixy/field-report',json=FieldReport(
                event_id='dixy-visit-1',kind='not_found').model_dump(mode='json'))
            assert r.status_code==200
            assert (await client.get('/api/lists/route/export.pdf?route_only=true')).status_code==409
            assert all(x['selected'] for x in engine.shopping.read('lists','route')['items'])
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_selected_quantity_enters_the_route_total():
    from grocery.models import QuantityPromotion
    sauce=item(source='pyaterochka',price=79.99).model_copy(update={
        'stock':8,
        'quantity_promotion':QuantityPromotion(price_rub=69.99,minimum_quantity=2,condition='от 2 шт')})
    row={'id':'sauce','offer':sauce.model_dump(),'quantity':1,'price_fresh':True,
         'observation':{'discount_confirmed':True}}
    data={'items':[row],'version':1}
    r=await route_lists(data,purchase_mode='in_store')
    assert r['skipped'][0]['reason']=='quantity_condition_not_met'
    row['quantity']=2
    def matrix(_):
        return httpx.Response(200,json={'code':'Ok','distances':[[0,100],[100,0]],'durations':[[0,80],[80,0]]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(matrix)) as client:
        r=await route_lists(data,purchase_mode='in_store',client=client)
    assert r['plans'][0]['total_rub']==139.98


@pytest.mark.asyncio
async def test_route_keeps_unknown_stock_and_restricted_entrance_optional():
    rows=[]
    for sid,source,channel,stock in [('372507','magnit','magnit_in_store',9),('known','dixy','direct',5),
                                     ('unknown','dixy','direct',None)]:
        offer=item(source=source,code=sid,price=50).model_copy(update={
            'sales_channel':channel,'stock':stock,'regular_price_rub':100})
        rows.append({'id':sid,'offer':offer.model_dump(),'quantity':1,'price_fresh':True,
                     'observation':{'discount_confirmed':True}})
    from grocery import list_workflow
    async def verify(_,items):
        return {x['id']:{'quantity':9} for x in items}
    from unittest.mock import patch
    matrix={'code':'Ok','distances':[[0,120],[120,0]],'durations':[[0,90],[90,0]]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,json=matrix))) as client:
        with patch.object(list_workflow,'verify_magnit',verify):
            route=await route_lists({'items':rows,'version':1},purchase_mode='in_store',client=client,transport=object())
    assert {x['reason'] for x in route['optional_stops']}=={'restricted_access','weak_shelf_evidence'}
    stop=route['plans'][0]['stops'][0]
    assert stop['store']['id']=='known' and stop['reason_item']
    assert stop['extra_distance_m']==240 and stop['walking_leg_seconds']==90
    assert route['plans'][0]['trip_seconds']==780 and route['plans'][0]['total_rub']==50


@pytest.mark.asyncio
async def test_route_checks_hours_at_arrival_and_respects_end_zone_and_limit():
    from datetime import datetime, timezone, timedelta
    departure=datetime(2026,12,2,6,56,tzinfo=timezone.utc)
    hours={'weeklySchedule':{'tuesday':{'isDayOff':True},'wednesday':{'dailySchedule':{
        'openingTime':'10:00','closingTime':'11:00'}}}}
    row=item(source='dixy',price=50)
    row.stock=10;row.regular_price_rub=100
    row.store.opening_hours={'observed_at':departure.isoformat(),'schedule':hours,
                             'timezone':'Europe/Moscow','source_url':'https://dixy.ru/'}
    item_data={'id':'dixy','offer':row.model_dump(),'quantity':1,'price_fresh':True,'observation':{'discount_confirmed':True}}
    matrix={'code':'Ok','distances':[[0,500,700],[500,0,350],[700,350,0]],
            'durations':[[0,300,480],[300,0,250],[480,250,0]]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,json=matrix))) as client:
        result=await route_lists({'items':[item_data],'version':1},purchase_mode='in_store',client=client,
            start_zone='pokra',end_zone='home',departure=departure,max_distance_m=900)
        assert result['status']=='ok' and result['end_zone']=='home'
        stop=result['plans'][0]['stops'][0]
        assert stop['arrival_at']==(departure+timedelta(minutes=5)).isoformat()
        assert stop['hours_source']=='https://dixy.ru/'
        result=await route_lists({'items':[item_data],'version':1},purchase_mode='in_store',client=client,
            start_zone='pokra',end_zone='home',departure=departure,max_distance_m=800)
        assert result['status']=='over_budget'


@pytest.mark.asyncio
async def test_release_selection_refresh_route_pdf_and_field_feedback(tmp_path, monkeypatch):
    import base64
    import os
    import subprocess
    import sys
    from datetime import datetime, timedelta, timezone

    from grocery import list_workflow, selected_refresh
    from grocery.deal_watch import Ledger
    from grocery.models import QuantityPromotion, now
    from grocery.wishlist import install as wishlist_routes, key_of
    from tests.test_deal_watch import offer as deal_offer
    from tests.test_shopping_workflow import ref, snapshot

    engine=Engine(tmp_path)
    app=FastAPI()
    shopping(app,engine,SearchJobs(engine.search))
    wishlist_jobs=wishlist_routes(app,engine)
    media=install(app,engine)
    old=(datetime.now(timezone.utc)-timedelta(minutes=30)).isoformat()

    sauce=item('pyaterochka','37PB',price=79.99,size=250,name='Соус Домшим соевый 250 мл')
    sauce.id=sauce.catalog_product_id='441234'
    sauce.store.name='Пятёрочка'
    sauce.store.address='Москва, Амурская улица, 1А корпус 3'
    sauce.quantity_promotion=QuantityPromotion(price_rub=69.99,minimum_quantity=2,condition='от 2 шт.')
    other=item('pyaterochka','33BA',price=39.99,size=200,name='Творог натуральный 200 г')
    other.id=other.catalog_product_id='441235'
    other.amount_unit='g'
    other.regular_price_rub=79.99
    other.store.name='Пятёрочка'
    other.store.address='Москва, Амурская улица, 1А корпус 1'
    other.store.longitude+=.001
    for offer in (sauce,other):
        offer.observed_at=old
    search_id,_=snapshot(engine,[sauce,other])
    token=app.state.wishlist.register('release',[o.model_dump() for o in (sauce,other)],'Подборка')
    keys=[key_of(o.model_dump()) for o in (sauce,other)]

    prices={
        sauce.id:[
            {'placement_type':'regular_secondary','value':79.99},
            {'placement_type':'promotional_primary','value':69.99,'price_signature':'от 2 шт.'},
        ],
        other.id:{'regular':79.99,'discount':39.99},
    }
    by_sku={o.id:o for o in (sauce,other)}
    by_store={o.store.id:o.store for o in (sauce,other)}
    calls=[]

    class X5:
        catalog_base='https://5d.5ka.ru/api'

        def __init__(self, _transport):
            pass

        async def operation(self, _request, read):
            return await read(self)

        async def store_payload(self, request):
            return by_store[request.pyaterochka_store]

        def parse_stores(self, store, _request):
            return [store], {}

        async def get(self, url, **params):
            code,_,sku=url.split('/')[-3:]
            original=by_sku[sku]
            assert code==original.store.id and params['mode']=='store'
            calls.append((code,sku))
            return {'plu':sku,'storeCode':code,'uom':'шт','name':original.name,
                    'stock':9,'is_available':True,'prices':prices[sku]}

    def walking_response(request):
        coordinates=request.url.path.split('/')[-1].split(';')
        points=[[float(value) for value in point.split(',')] for point in coordinates]
        if '/table/' in request.url.path:
            size=len(points)
            matrix=[[0 if a==b else 200 for b in range(size)] for a in range(size)]
            return httpx.Response(200,json={'code':'Ok','distances':matrix,'durations':matrix})
        return httpx.Response(200,json={'code':'Ok','waypoints':[{'distance':0} for _ in points],
            'routes':[{'geometry':{'type':'LineString','coordinates':points}}]})

    calculate=list_workflow.route_lists

    async def route_with_recorded_geometry(data, **options):
        async with httpx.AsyncClient(transport=httpx.MockTransport(walking_response)) as router:
            return await calculate(data,client=router,**options)

    async def hours_from_fixture(_engine, _data):
        pass

    monkeypatch.setattr(selected_refresh,'BackgroundX5',X5)
    monkeypatch.setattr(list_workflow,'route_lists',route_with_recorded_geometry)
    monkeypatch.setattr('grocery.store_hours.refresh_route_hours',hours_from_fixture)

    # A local PNG keeps the PDF test independent of a product CDN.
    images=[
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGOoMNcHAAIJAN+bQ49eAAAAAElFTkSuQmCC',
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGOwTVoHAAItAU7zmBzrAAAAAElFTkSuQmCC',
    ]
    for o,png in zip((sauce,other),images,strict=True):
        filename=media.key(o)+'.png'
        media.write_file(filename,base64.b64decode(png))
        media.save(o,{'id':o.id,'name':o.name,'observed_at':now(),'cached_image':filename,'mime':'image/png',
                      'images':[f'https://catalog-images.x5static.net/product/{o.id}/800x800.png']})

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as client:
            async def post(path, body=None):
                return (await client.post(path,json=body)).raise_for_status().json()

            async def finish(job, prefix):
                while job.get('status')=='running':
                    job=(await client.get(prefix+job['job_id'])).raise_for_status().json()
                assert job.get('status')=='complete',job.get('error_code')
                return job

            await post('/api/wishlist/import/release/'+token,{'selected':keys,'revision':1})
            wishes=await finish(await post('/api/wishlist/refresh',{'keys':keys}),'/api/wishlist/jobs/')
            assert wishes['check_summary']['read']==2
            assert wishes['counts']['wishlist']==2

            saved=await post('/api/shopping-lists',{'search_id':search_id,'name':'Контроль маршрута',
                'items':[{**ref(sauce).model_dump(),'quantity':2},ref(other).model_dump()]})
            list_id=saved['id']
            path='/api/lists/'+list_id
            await finish(await post('/api/shopping-lists/'+list_id+'/refresh',{'purchase_mode':'in_store'}),
                         '/api/shopping-refresh-jobs/')
            assert len(calls)==4 and set(calls)=={(o.store.id,o.id) for o in (sauce,other)}

            route=await post(path+'/walk',{'purchase_mode':'in_store'})
            plan=route['plans'][0]
            assert route['status']=='ok' and plan['item_count']==2 and len(plan['stops'])==2
            assert plan['total_rub']==179.97 and plan['geometry'] and plan['map_url'].startswith('https://yandex.ru/maps/')
            price_by_sku={row['offer']['id']:row['purchase_quote'] for stop in plan['stops'] for row in stop['items']}
            assert price_by_sku[sauce.id]['unit_rub']==69.99 and price_by_sku[sauce.id]['total_rub']==139.98
            assert 'data:image/png;base64,' in (await client.get(path+'/export')).raise_for_status().text

            pdf_path=path+'/export.pdf?route_only=true'
            runtime=Path(os.environ.get('GROCERY_PDF_PYTHON',
                sys.executable))
            if runtime.is_file():
                pdf=(await client.get(pdf_path)).raise_for_status()
                assert pdf.headers['content-type']=='application/pdf' and pdf.content.startswith(b'%PDF-')
                subprocess.run([str(runtime),'-c',"""
from io import BytesIO
import sys
from pypdf import PdfReader

pdf = PdfReader(BytesIO(sys.stdin.buffer.read()))
pages = [page.extract_text() for page in pdf.pages]
assert any('179.97 ₽' in page and 'Схема пешеходного пути' in page for page in pages)
assert any('1. Пятёрочка' in page and 'Соус Домшим соевый 250 мл' in page and '139.98 ₽' in page for page in pages)
assert any('2. Пятёрочка' in page and 'Творог натуральный 200 г' in page and '39.99 ₽' in page for page in pages)
assert sum(len(page.images) for page in pdf.pages) == 2
links = [ref.get_object().get('/A', {}).get('/URI', '')
         for page in pdf.pages for ref in page.get('/Annots', [])]
assert sum(url.startswith('https://catalog-images.x5static.net/product/') for url in links) == 2
assert sum(url.startswith('https://yandex.ru/maps/') for url in links) == 1
"""],input=pdf.content,check=True,timeout=10)

            feedback_id=saved['items'][0]['id']
            await post(path+'/items/'+feedback_id+'/field-report',
                       {'event_id':'release-not-found','kind':'not_found'})
            assert (await client.get(pdf_path)).status_code==409
            replacement=await post(path+'/walk',{'purchase_mode':'in_store'})
            assert replacement['plans'][0]['total_rub']==39.99
            assert replacement['skipped'][0]['reason']=='shopper_report_unresolved'
            assert (await client.get('/api/wishlist')).json()['counts']['wishlist']==2

            ledger=Ledger(tmp_path)
            deal=deal_offer('release-new')
            ledger.compare([deal],{'items':[]})
            notifications=(await client.get('/api/notifications')).raise_for_status().json()
            entries=[r for r in notifications['new_deals'] if r['id']==deal['id']]
            assert len(entries)==1 and entries[0]['discount_percent']==50
            await post('/api/notifications/ack',{'event_ids':[entries[0]['event_id']]})
            ledger.compare([deal],{'items':[]})
            remaining=(await client.get('/api/notifications')).raise_for_status().json()
            assert not remaining['new_deals']
    finally:
        await wishlist_jobs.close()
        await engine.transport.close()
