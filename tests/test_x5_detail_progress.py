"""Durable X5 detail coverage, independent of price and the search cursor."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import Location, SearchRequest
from grocery.shopping_api import install
from grocery.x5 import PyaterochkaScoped, x5_detail_identity


class NativeDetails:
    def __init__(self):
        self.ids = [str(1000001+i) for i in range(13)]
        self.names = {sku:f'Творог Тестовый {i} 200 г' for i,sku in enumerate(self.ids)}
        self.unpriced = {self.ids[-1]}
        self.bad_detail = None
        self.calls = []
        self.card = json.loads((Path(__file__).parent/'fixtures/x5_selected_detail.json').read_text())

    async def get(self,url,*,params):
        self.calls.append((url,dict(params)))
        if '/cita/v1/stores/' in url:
            return {'sap_code':'T001','address':'Москва, Тестовая улица, 1','lat':55.8,'lon':37.7}
        if url.endswith('/search'):
            return {'store_id':'T001','products':[
                {'plu':sku,'name':self.names[sku],'uom':'шт','store_id':'T001',
                 'prices':{} if sku in self.unpriced else {'regular':50+i}}
                for i,sku in enumerate(self.ids)]}
        assert '/products/' in url
        sku = url.rsplit('/',1)[1]
        if sku == self.ids[0] and self.bad_detail == 'read_failed':
            httpx.Response(503,request=httpx.Request('GET',url)).raise_for_status()
        result = {**deepcopy(self.card),'plu':int(sku),'name':self.names[sku],
                  'package_quantity':'200 г','store_id':'T001',
                  'prices':[{'placement_type':'regular_primary','value':'70.00'}]}
        if sku == self.ids[0]:
            if self.bad_detail == 'store':result['store_id']='T002'
            elif self.bad_detail == 'sku':result['plu']=1000099
            elif self.bad_detail == 'variant':result['name']='Творог Другой 200 г'
        return result


def request():
    return SearchRequest(query='творог',sources=['pyaterochka'],pyaterochka_store='T001',per_source_limit=20,
        location=Location(address='Москва, Тестовый адрес',latitude=55.8,longitude=37.7,radius_m=3000))


async def progress(engine):
    app = FastAPI()
    install(app,engine,SearchJobs(engine.search))
    async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
        response = await client.get('/api/catalog-progress?pyaterochka_store_id=T001')
    assert response.status_code == 200
    return response.json()


@pytest.mark.asyncio
async def test_x5_thirteen_index_skus_twelve_details_survive_restart_without_requests(tmp_path):
    engine = Engine(tmp_path)
    native = NativeDetails()
    engine.transport.x5_json = native.get
    try:
        result = await PyaterochkaScoped(engine.transport).search(request())
        assert len(result.offers)==12
        assert len([url for url,_ in native.calls if '/products/' in url])==12
        page, = result.browser_evidence['pagination']
        assert len(page['x5_detail_anchors'])==13
        assert len(page['x5_detail_observations'])==12
        assert all(event['state']=='verified' for event in page['x5_detail_observations'].values())
        engine._save_snapshot(request(),[result])
        engine.price_history.record(request(),result)
        prices = [(offer.id,offer.price_rub,offer.observed_at) for offer in result.offers]
        with engine.price_history.connect() as db:
            history = db.execute('SELECT * FROM prices ORDER BY identity').fetchall()
        cursor, = engine.catalog_queue.rows()
    finally:
        await engine.transport.close()

    reopened = Engine(tmp_path)
    async def forbidden(*args,**kwargs):
        raise AssertionError('The progress endpoint must not read the retailer')
    reopened.transport.x5_json = forbidden
    try:
        report = await progress(reopened)
        summary, = report['x5_details']
        assert (summary['index_skus'],summary['usable_anchors'],summary['verified_details'],summary['pending'])==(13,13,12,1)
        assert summary['index_without_anchor']==0 and summary['assortment_total'] is None
        assert summary['full_assortment_verified'] is False
        assert summary['generation']==cursor['x5_detail_generation']
        pending = next(row for row in summary['records'] if row['sku']==native.ids[-1])
        assert pending['detail_status']=='pending' and pending['detail_observed_at'] is None
        assert pending['amount']==200 and pending['amount_unit']=='g'
        assert not {'price_rub','availability','stock'} & pending.keys()
        verified = [row for row in summary['records'] if row['detail_status']=='verified']
        assert all(row['detail_observed_at'] for row in verified)
        assert all('x5_details' not in row for row in report['passes'])
        assert reopened.catalog_queue.get(cursor['id'])['state']['next_offset'] is None
        with reopened.price_history.connect() as db:
            assert db.execute('SELECT * FROM prices ORDER BY identity').fetchall()==history
        assert [(offer.id,offer.price_rub,offer.observed_at) for offer in result.offers]==prices
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
async def test_x5_previous_day_fields_remain_visible_after_zero_page_failure(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    native = NativeDetails()
    engine.transport.x5_json = native.get
    try:
        req = request()
        result = await PyaterochkaScoped(engine.transport).search(req)
        engine._save_snapshot(req, [result])
        queue = engine.catalog_queue
        cursor, = queue.rows()
        selected = queue.select_x5_details(cursor['id'], 1)
        record, = selected['records']
        observed_at = datetime.fromtimestamp(cursor['state']['read_at'], ZoneInfo('Europe/Moscow'))
        detail = {'identity':list(x5_detail_identity(record['anchor'])), 'state':'verified', 'verified_name':record['name'],
                  'source_url':f"https://5d.5ka.ru/api/catalog/v2/stores/T001/products/{record['sku']}",
                  'observed_at':observed_at.isoformat(), 'fields_checked':True,
                  'nutrition':{'basis':'100g','kcal':80,'protein':0,'fat':0,'carbs':20},
                  'photo':{'state':'working','url':'https://catalog-images.x5static.net/product/1000013.jpeg',
                           'mime':'image/jpeg','sha256':'a'*64,'checked_at':observed_at.isoformat()}}
        assert queue.save_x5_detail(cursor['id'], selected['generation'], record, detail)
        midnight = observed_at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        later = midnight.timestamp() + 1
        monkeypatch.setattr('grocery.catalog_queue.time', SimpleNamespace(time=lambda: later))

        before, = (await progress(engine))['x5_details']
        assert (before['index_skus'], before['usable_anchors'], before['verified_details']) == (13, 13, 13)
        assert before['day'] == cursor['read_day'] and before['historical'] is True
        assert before['full_kbju'] == 13 and before['working_photo'] == 1
        archived = next(value for value in before['records'] if value['sku'] == record['sku'])
        assert archived['detail_observed_at'] == detail['observed_at']
        assert before['field_pending'] == before['field_ready'] == 0
        assert all(value['field_ready_at'] is None for value in before['records'])
        assert queue.select_x5_details(cursor['id'], 1)['status'] == 'index_day_changed'
        assert not queue.save_x5_detail(cursor['id'], selected['generation'], record, detail)

        failure = {'stage':'index', 'code':'http_forbidden', 'http_status':403}
        failed = {**cursor['state'], 'read_at':later, 'read_failure':failure}
        queue.record(req, failed, advance=True, pages_read=0, error=failure['code'])
        after, = (await progress(engine))['x5_details']
        assert after == before
        paused = queue.get(cursor['id'])
        assert paused['status'] == 'paused' and paused['last_error'] == failure['code']
        assert paused['state']['read_at'] == cursor['state']['read_at']
        assert paused['state']['read_failure'] == failure and paused['last_attempt'] == later
        assert queue.source_retry_after('pyaterochka') > later

        repeated = result.model_copy(deep=True)
        page, = repeated.browser_evidence['pagination']
        page['read_at'] = later
        repeated_at = midnight.isoformat()
        for value in page['x5_detail_anchors'].values():
            value['listed_at'] = repeated_at
        for value in page['x5_detail_observations'].values():
            value['observed_at'] = repeated_at
        queue.record(req, page, catalog_result=repeated)
        repeated_progress, = (await progress(engine))['x5_details']
        assert repeated_progress == before
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_x5_variant_change_and_new_generation_do_not_inherit_detail_status(tmp_path):
    engine = Engine(tmp_path)
    native = NativeDetails()
    engine.transport.x5_json = native.get
    try:
        first = await PyaterochkaScoped(engine.transport).search(request())
        engine._save_snapshot(request(),[first])
        before, = engine.catalog_queue.x5_detail_progress()
        native.names[native.ids[0]]='Творог Другой 300 г'
        native.unpriced.add(native.ids[0])
        changed = await PyaterochkaScoped(engine.transport).search(request())
        engine._save_snapshot(request(),[changed])
        summary, = engine.catalog_queue.x5_detail_progress(include_records=True)
        assert summary['generation']==before['generation']
        assert (summary['index_skus'],summary['usable_anchors'],summary['verified_details'],summary['pending'])==(13,13,11,2)
        variant = next(row for row in summary['records'] if row['sku']==native.ids[0])
        assert variant['name']=='Творог Другой 300 г' and variant['amount']==300
        assert variant['detail_status']=='pending' and variant['detail_observed_at'] is None
        row, = engine.catalog_queue.rows()
        engine.catalog_queue.restart_offset_index(request(),row['state'])
        reset, = (await progress(engine))['x5_details']
        assert reset['generation']!=summary['generation']
        assert (reset['index_skus'],reset['usable_anchors'],reset['verified_details'],reset['pending'])==(0,0,0,0)
        # A late result from the superseded read cannot reactivate its proof.
        engine._save_snapshot(request(),[first])
        after, = engine.catalog_queue.x5_detail_progress()
        assert after['generation']==reset['generation'] and after['verified_details']==0
        import sqlite3
        with sqlite3.connect(engine.catalog_queue.path) as db:
            assert db.execute('SELECT count(*) FROM x5_detail_records WHERE generation=?',(before['generation'],)).fetchone()[0]==14
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('bad',['store','sku','variant'])
async def test_x5_detail_is_not_confirmed_for_foreign_context_or_variant(tmp_path,bad):
    engine = Engine(tmp_path)
    native = NativeDetails()
    native.bad_detail = bad
    engine.transport.x5_json = native.get
    try:
        result = await PyaterochkaScoped(engine.transport).search(request())
        engine._save_snapshot(request(),[result])
        summary, = engine.catalog_queue.x5_detail_progress(include_records=True)
        assert summary['usable_anchors']==13 and summary['verified_details']==11
        first = next(row for row in summary['records'] if row['sku']==native.ids[0])
        assert first['detail_status'] in {'context_unverified','variant_unverified'}
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('conflict',['store','variant'])
async def test_x5_failed_read_keeps_verified_time_but_explicit_conflict_invalidates_it(tmp_path,conflict):
    engine = Engine(tmp_path)
    native = NativeDetails()
    engine.transport.x5_json = native.get
    try:
        first = await PyaterochkaScoped(engine.transport).search(request())
        engine._save_snapshot(request(),[first])
        before, = engine.catalog_queue.x5_detail_progress(include_records=True)
        prior = next(row for row in before['records'] if row['sku']==native.ids[0])
        native.bad_detail = 'read_failed'
        failed = await PyaterochkaScoped(engine.transport).search(request())
        engine._save_snapshot(request(),[failed])
        kept, = engine.catalog_queue.x5_detail_progress(include_records=True)
        current = next(row for row in kept['records'] if row['sku']==native.ids[0])
        assert kept['verified_details']==12
        assert current['detail_status']=='verified'
        assert current['detail_observed_at']==prior['detail_observed_at']
        native.bad_detail = conflict
        changed = await PyaterochkaScoped(engine.transport).search(request())
        engine._save_snapshot(request(),[changed])
        rejected, = engine.catalog_queue.x5_detail_progress(include_records=True)
        current = next(row for row in rejected['records'] if row['sku']==native.ids[0])
        assert rejected['verified_details']==11 and rejected['pending']==2
        assert current['detail_status']==('context_unverified' if conflict=='store' else 'variant_unverified')
    finally:
        await engine.transport.close()
