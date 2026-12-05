"""Atomic product-field writes never mutate the accepted X5 index or prices."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from threading import Barrier
import time

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_queue import CatalogQueue
from grocery.engine import Engine
from grocery.models import Offer, SearchRequest, SourceResult, Store
from grocery.x5_field_store import X5ProductFields
from tests.test_globus_label_routes import install_search_product_route
from grocery.x5 import x5_detail_identity


def iso(stamp):
    return datetime.fromtimestamp(stamp,timezone.utc).isoformat()


def test_x5_detail_schema_upgrade_preserves_rows_with_concurrent_open(tmp_path):
    database = tmp_path / "catalog-queue.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE x5_detail_records (
            cursor_id TEXT NOT NULL, generation TEXT NOT NULL, sku TEXT NOT NULL,
            identity TEXT NOT NULL, listed_at REAL NOT NULL, anchor TEXT NOT NULL,
            detail_observed_at REAL, detail TEXT, PRIMARY KEY(cursor_id,generation,sku,identity))""")
        db.execute("INSERT INTO x5_detail_records VALUES (?,?,?,?,?,?,?,?)",
                   ("cursor","generation","123","identity",100,"{}",None,None))
    start = Barrier(4)

    def open_queue(_):
        start.wait(timeout=5)
        return CatalogQueue(tmp_path).path

    with ThreadPoolExecutor(max_workers=4) as threads:
        assert list(threads.map(open_queue, range(4))) == [database]*4
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT sku,last_attempt_at,last_attempt_state FROM x5_detail_records").fetchall() == [
            ("123",None,None)]


@pytest.fixture
def saved(tmp_path):
    queue = CatalogQueue(tmp_path)
    clock = time.time()
    store = Store(id='T001',name='Пятёрочка',address='Москва, Тестовая улица, 1',latitude=55.8,longitude=37.7)
    ids = [str(1000001+i) for i in range(13)]
    anchors = {sku:{'sku':sku,'name':f'Творог Тестовый {i} 200 г','amount':200.0,'amount_unit':'g',
        'store_id':store.id,'listed_at':iso(clock-1),
        'listing_url':'https://5d.5ka.ru/api/catalog/v3/stores/T001/search'} for i,sku in enumerate(ids)}
    details = {sku:{'state':'verified','identity':list(x5_detail_identity(anchors[sku])),
        'source_url':f'https://5d.5ka.ru/api/catalog/v2/stores/T001/products/{sku}',
        'verified_name':anchors[sku]['name'],'observed_at':iso(clock-.5)} for sku in ids[:12]}
    state = {'source':'pyaterochka','store':store.model_dump(),'query':'творог',
        'offset':0,'next_offset':None,'limit':20,'product_ids':ids,'processed_product_ids':ids,
        'read_at':clock,'x5_detail_anchors':anchors,'x5_detail_observations':details}
    request = SearchRequest(query='творог',sources=['pyaterochka'])
    result = SourceResult(source='pyaterochka',status='partial',stores=[store])
    row = queue.record(request,state,catalog_result=result)
    return queue,row['id'],request


def detail(record,**fields):
    value = {'state':'verified','identity':list(x5_detail_identity(record['anchor'])),
        'source_url':f"https://5d.5ka.ru/api/catalog/v2/stores/T001/products/{record['sku']}",
        'verified_name':record['name'],'observed_at':iso(time.time())}
    value.update(fields)
    return value


def untouched(queue):
    with sqlite3.connect(queue.path) as db:
        return (db.execute('SELECT * FROM cursors').fetchall(),
                db.execute('SELECT * FROM catalog_batches').fetchall(),
                db.execute('SELECT * FROM catalog_source_pauses').fetchall())


def test_x5_staged_fields_allow_same_card_time_and_survive_reopen(saved):
    queue,key,_ = saved
    selected = queue.select_x5_details(key,1)
    record, = selected['records']
    assert record['sku']=='1000013' and record['detail_status']=='pending'
    before = untouched(queue)
    label = {'basis':'100g','kcal':80,'protein':0,'fat':0,'carbs':20}
    first = detail(record,fields_retry=True,nutrition=label,price_rub=1,stock=999)
    assert queue.save_x5_detail(key,selected['generation'],record,first)
    summary, = queue.x5_detail_progress()
    assert summary['full_kbju']==1 and summary['working_photo']==0
    photo = {'state':'working','url':'https://catalog-images.x5static.net/product/1000013.jpeg',
             'mime':'image/jpeg','sha256':'a'*64,'checked_at':iso(time.time())}
    final = {**first,'fields_checked':True,'photo':photo}
    final.pop('fields_retry')
    assert queue.save_x5_detail(key,selected['generation'],record,final)
    reopened = CatalogQueue(queue.path.parent)
    summary, = reopened.x5_detail_progress(include_records=True)
    assert summary['verified_details']==13 and summary['pending']==0
    assert summary['full_kbju']==summary['working_photo']==1
    assert summary['field_pending']==summary['field_ready']==12
    current = next(r for r in summary['records'] if r['sku']==record['sku'])
    assert current['detail_observed_at']==first['observed_at']
    assert current['detail']['fields_checked'] is True
    assert 'price_rub' not in current['detail'] and 'stock' not in current['detail']
    assert untouched(reopened)==before
    # Replaying the preliminary checkpoint cannot undo the completed photo phase.
    assert reopened.save_x5_detail(key,selected['generation'],record,first)
    summary, = reopened.x5_detail_progress()
    assert summary['working_photo']==1 and summary['field_pending']==12


@pytest.mark.parametrize('collision',['digest','url','both'])
def test_x5_duplicate_photos_exclude_both_skus_but_keep_names_nutrition_and_retry_state(saved,collision):
    queue,key,_ = saved
    selected = queue.select_x5_details(key,3)
    records = selected['records']
    label = {'basis':'100g','kcal':80,'protein':0,'fat':0,'carbs':20}
    first_url = 'https://catalog-images.x5static.net/product/first.jpeg'
    before = untouched(queue)
    for index,record in enumerate(records):
        photo = {'state':'working','mime':'image/jpeg','checked_at':iso(time.time()),
            'url':first_url if index==0 or index==1 and collision in {'url','both'}
                  else f'https://catalog-images.x5static.net/product/{record["sku"]}.jpeg',
            'sha256':'a'*64 if index==0 or index==1 and collision in {'digest','both'} else str(index+1)*64}
        assert queue.save_x5_detail(key,selected['generation'],record,
            detail(record,fields_checked=True,nutrition=label,photo=photo))
        summary, = queue.x5_detail_progress()
        if index==0:
            assert summary['working_photo']==1
    summary, = queue.x5_detail_progress(include_records=True)
    assert summary['working_photo']==1  # Only the third, unrelated exact photo remains.
    assert summary['verified_details']==13 and summary['pending']==0
    assert summary['full_kbju']==3 and summary['field_pending']==summary['field_ready']==10
    stored = {row['sku']:row for row in summary['records']}
    for record in records:
        assert stored[record['sku']]['detail']['verified_name']==record['name']
        assert stored[record['sku']]['detail']['nutrition']['protein']==0
        assert stored[record['sku']]['detail']['photo']['state']=='working'
    assert untouched(queue)==before


def test_x5_photo_collision_is_scoped_to_one_published_queue_set(saved):
    queue,key,request = saved
    first = queue.select_x5_details(key,1)
    record, = first['records']
    photo = {'state':'working','url':'https://catalog-images.x5static.net/product/shared.jpeg',
             'mime':'image/jpeg','sha256':'a'*64,'checked_at':iso(time.time())}
    assert queue.save_x5_detail(key,first['generation'],record,detail(record,fields_checked=True,photo=photo))
    original = queue.get(key)
    state = {**original['state'],'query':'другой поиск','read_at':time.time()}
    other = queue.record(request.model_copy(update={'query':state['query']}),state,
        catalog_result=SourceResult(source='pyaterochka',status='partial',
            stores=[Store.model_validate(state['store'])]))
    selected = queue.select_x5_details(other['id'],20)
    different_sku = next(item for item in selected['records'] if item['sku']!=record['sku'])
    assert queue.save_x5_detail(other['id'],selected['generation'],different_sku,
        detail(different_sku,fields_checked=True,photo=photo))
    summaries = queue.x5_detail_progress()
    assert len(summaries)==2 and all(summary['working_photo']==1 for summary in summaries)


def test_x5_failed_card_cools_down_without_refreshing_prior_verified_time(saved,monkeypatch):
    queue,key,_ = saved
    selected = queue.select_x5_details(key,20)
    baseline = next(r for r in selected['records'] if r['sku']=='1000001')
    original = baseline['detail_observed_at']
    failed = detail(baseline,state='read_failed')
    assert queue.save_x5_detail(key,selected['generation'],baseline,failed)
    current = queue.select_x5_details(key,20)
    assert baseline['sku'] not in {r['sku'] for r in current['records']}
    summary, = queue.x5_detail_progress(include_records=True)
    kept = next(r for r in summary['records'] if r['sku']==baseline['sku'])
    assert kept['detail_status']=='verified' and kept['detail_observed_at']==original
    assert summary['field_pending']==13 and summary['field_ready']==12
    later = time.time()+901
    day = queue.get(key)['read_day']
    monkeypatch.setattr('grocery.catalog_queue.time.time',lambda:later)
    # Isolate the card cooldown here; the next test checks the day boundary.
    monkeypatch.setattr('grocery.catalog_queue.observation_day',lambda _:day)
    assert baseline['sku'] in {r['sku'] for r in queue.select_x5_details(key,20)['records']}


def test_x5_stale_anchor_generation_and_old_day_are_rejected(saved,monkeypatch):
    queue,key,request = saved
    selected = queue.select_x5_details(key,1)
    record, = selected['records']
    before = untouched(queue)
    for field,value in (('identity_key','wrong'),('listed_at',iso(time.time())),('sku','1000099')):
        changed = {**record,field:value}
        assert not queue.save_x5_detail(key,selected['generation'],changed,detail(record))
    assert not queue.save_x5_detail(key,'other-generation',record,detail(record))
    assert untouched(queue)==before
    day = queue.get(key)['read_day']
    with monkeypatch.context() as patch:
        patch.setattr('grocery.catalog_queue.observation_day',lambda _:day+'-old')
        assert queue.select_x5_details(key,1)['status']=='index_day_changed'
        assert not queue.save_x5_detail(key,selected['generation'],record,detail(record))
    queue.restart_offset_index(request,queue.get(key)['state'])
    assert not queue.save_x5_detail(key,selected['generation'],record,detail(record))


def test_x5_ambiguous_current_anchor_cannot_be_selected_or_saved(saved):
    queue,key,_ = saved
    selected = queue.select_x5_details(key,1)
    record, = selected['records']
    anchor = {**record['anchor'],'name':'Творог Другой 200 г'}
    identity = hashlib.sha256(json.dumps(x5_detail_identity(anchor),ensure_ascii=False).encode()).hexdigest()
    with sqlite3.connect(queue.path) as db:
        db.execute('''INSERT INTO x5_detail_records
            (cursor_id,generation,sku,identity,listed_at,anchor) VALUES(?,?,?,?,?,?)''',
            (key,selected['generation'],record['sku'],identity,
             datetime.fromisoformat(record['listed_at']).timestamp(),json.dumps(anchor)))
    assert record['sku'] not in {r['sku'] for r in queue.select_x5_details(key,20)['records']}
    assert not queue.save_x5_detail(key,selected['generation'],record,detail(record))


@pytest.mark.parametrize('bad',[
    {'nutrition':{'basis':'unknown','protein':1}},
    {'nutrition':{'basis':'100g','protein':-1}},
    {'photo':{'state':'working','url':'https://example.com/image.jpg'}},
    {'fields_checked':'true'},
    {'verified_name':'Творог Другой 200 г'},
])
def test_x5_field_store_rejects_unverified_fields_without_mutation(saved,bad):
    queue,key,_ = saved
    selected = queue.select_x5_details(key,1)
    record, = selected['records']
    before = untouched(queue)
    assert not queue.save_x5_detail(key,selected['generation'],record,detail(record,**bad))
    assert untouched(queue)==before


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['exact','wrong_branch','wrong_variant','legacy_label','expired','identity_rejected'])
async def test_x5_saved_fields_apply_only_to_the_current_exact_offer(saved, case, monkeypatch):
    queue, key, request = saved
    selected = queue.select_x5_details(key,1)
    record, = selected['records']
    label = {'basis':'100g','kcal':120,'protein':15,'fat':3,'carbs':4}
    basis_url = 'https://5ka-cdn.x5static.net/_next/static/chunks/pages/product/exact-fixture.js'
    photos = {'state':'working','url':'https://catalog-images.x5static.net/product/exact-fixture.jpeg',
              'mime':'image/jpeg','sha256':'a'*64,'checked_at':iso(time.time())}
    observed = detail(record, nutrition=label, fields_checked=True, photo=photos)
    if case!='legacy_label':
        observed['basis_source_url'] = basis_url
    assert queue.save_x5_detail(key,selected['generation'],record,observed)
    if case=='identity_rejected':
        assert queue.save_x5_detail(key,selected['generation'],record,detail(record,state='variant_unverified'))
    if case=='expired':
        monkeypatch.setattr('grocery.x5_field_store.MAX_AGE',0)

    store = Store.model_validate(selected['store'])
    if case=='wrong_branch':
        store = store.model_copy(update={'address':'Москва, Другая улица, 9'})
    sku = record['sku']
    original = Offer(id=sku,catalog_product_id=sku,source='pyaterochka',name=record['name'],store=store,
                     store_context_verified=True,fulfillment='pickup',price_rub=70.99,
                     price_basis='package',amount=record['amount'],amount_unit=record['amount_unit'],
                     availability='unknown',observed_at=iso(time.time()))
    if case=='wrong_variant':
        original = original.model_copy(update={'name':'Творог с изюмом 200 г'})
    engine = Engine(queue.path.parent)
    try:
        async def live_source(source, search_request):
            assert source=='pyaterochka'
            return SourceResult(source=source,status='partial',read_method='api',offers=[original],stores=[store])

        monkeypatch.setattr(engine,'_fetch_source',live_source)
        fresh = await engine.run_source('pyaterochka',request)
        search_id = engine._save_snapshot(request,[fresh])
        app = FastAPI()
        install_search_product_route(app,engine)
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as api:
            response = await api.get(f'/api/search/{search_id}/product',params={'source':'pyaterochka','offer_id':sku})
        returned = response.raise_for_status().json()['product']
        assert returned['price_rub']==original.price_rub and returned['observed_at']==original.observed_at
        assert returned['stock'] is None and returned['availability']=='unknown'
        if case=='exact':
            assert returned['nutrition']['kcal']==120
            origin = returned['metrics']['nutrition_observation']
            assert origin['basis_source_url']==basis_url and origin['observed_at']==observed['observed_at']
            assert origin['cache_hit'] is True
        else:
            assert returned['nutrition']['basis']=='unknown' and 'nutrition_observation' not in returned['metrics']
        if case in ('exact','legacy_label'):
            assert returned['metrics']['product_photo']['verification']==photos
            retained, = X5ProductFields(queue.path.parent).apply_offers(fresh.offers)
            assert retained.metrics['product_photo']['verification']==photos
        else:
            assert 'product_photo' not in returned['metrics']
    finally:
        await engine.transport.close()
