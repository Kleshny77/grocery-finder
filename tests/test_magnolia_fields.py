import asyncio
import json
import sqlite3
import time

import httpx
import pytest

from grocery.budget import BudgetClient
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.magnolia import BASE, SELECTOR, Magnolia
from grocery.magnolia_fields import catalogue_field_target, pending_field_skus
from grocery.models import SearchRequest
from tests.test_magnolia_category import (CATEGORY, category_api, category_context_response,
                                        category_page, category_request, continue_category, stored_prices)
from tests.test_product_media import png


FIRST, SECOND = '101', '102'
PHOTO_PATH = '/upload/iblock/test/milk-101.png'


class FieldSource:
    def __init__(self, *, photo_status=200, partial_second=False):
        self.calls = []
        self.photo_status = photo_status
        self.partial_second = partial_second

    @property
    def details(self):
        return [path for method,path in self.calls if method == 'GET'
                and path in {'/catalog/moloko_101/','/catalog/moloko_102/'}]

    @property
    def photos(self):
        return [path for method,path in self.calls if method == 'GET' and path.startswith('/upload/')]

    def handle(self, request):
        assert request.url.host == 'shop.mgnl.ru'
        self.calls.append((request.method,request.url.path))
        if response := category_context_response(request):
            return response
        if request.url.path == CATEGORY:
            # The second SKU is a published category member even without a price.
            listing = category_page((101,102),price=91,count='2 товара',native_id=394,navigation='')
            listing = listing.replace('data-m-product="102" data-price="91"',
                                      'data-m-product="102" data-price="0"')
            return httpx.Response(200,headers={'Content-Type':'text/html'},text=listing)
        if request.url.path in {'/catalog/moloko_101/','/catalog/moloko_102/'}:
            sku = FIRST if request.url.path.endswith('101/') else SECOND
            state = json.dumps({'hasStore':True,'store':{'id':9},'pickup':True,'regionId':99})
            # Exact product identity and label do not depend on a visible price.
            body = (f'<script id="mgnl-state">{state}</script><h1>Молоко {sku} 900 г</h1>'
                    f'<section data-m-pdp-buy data-m-product="{sku}" data-measure="шт"></section>')
            if sku == FIRST:
                body += (f'<img class="m-pgal__img" src="{PHOTO_PATH}" alt="Молоко 101 900 г">'
                    '<section class="m-pdp-facts__nutri"><h2>Пищевая ценность на 100 г</h2>'
                    '<span class="m-nutri__value">42</span><span class="m-nutri__label">ккал</span>'
                    '<span class="m-nutri__value">3 г</span><span class="m-nutri__label">белки</span>'
                    '<span class="m-nutri__value">0 г</span><span class="m-nutri__label">жиры</span>'
                    '<span class="m-nutri__value">5 г</span><span class="m-nutri__label">углеводы</span></section>')
            elif self.partial_second:
                body += ('<section class="m-pdp-facts__nutri"><h2>Пищевая ценность на 100 г</h2>'
                         '<span class="m-nutri__value">42</span><span class="m-nutri__label">ккал</span>'
                         '<span class="m-nutri__value">3 г</span><span class="m-nutri__label">белки</span>'
                         '<span class="m-nutri__value">0 г</span><span class="m-nutri__label">жиры</span></section>')
            return httpx.Response(200,headers={'Content-Type':'text/html'},text=body)
        if request.url.path == PHOTO_PATH:
            if self.photo_status != 200:
                return httpx.Response(self.photo_status,headers={'Retry-After':'3600'},text='private-denial-body')
            return httpx.Response(200,headers={'Content-Type':'image/png'},content=png())
        raise AssertionError('Unexpected retailer request: '+request.url.path)


async def new_engine(runtime, source):
    result = Engine(runtime)
    await result.transport.http.aclose()
    result.transport.http = BudgetClient(transport=httpx.MockTransport(source.handle),follow_redirects=True)
    return result


def install_source(monkeypatch, source):
    monkeypatch.setattr('grocery.magnolia_fields.REQUEST_INTERVAL',0)
    monkeypatch.setattr(Magnolia,'client',lambda _:BudgetClient(
        base_url=BASE,transport=httpx.MockTransport(source.handle),follow_redirects=True))


async def submit_fields(api, queue_id, limit=1, *, max_requests=None):
    async def submit():
        body = {'queue_id':queue_id,'magnolia_field_limit':limit}
        if max_requests is not None:
            body['max_requests'] = max_requests
        reply = (await api.post('/api/catalog-queue/continue',json=body)).raise_for_status().json()
        while reply.get('status') == 'running':
            reply = (await api.get('/api/catalog-queue/jobs/'+reply['job_id'])).raise_for_status().json()
        return reply
    return await asyncio.wait_for(submit(),10)


def pass_prices(engine):
    path = engine.transport.runtime/'catalog-progress.sqlite3'
    with sqlite3.connect(f'{path.as_uri()}?mode=ro',uri=True) as db:
        rows = [json.loads(value) for value, in db.execute('SELECT data FROM passes')]
    return {row['key']:{key:row.get(key) for key in ('ids','pages','total','complete','started_at',
                                                   'last_observed_at','sku_prices','published_category')}
            for row in rows if row['source'] == 'magnolia'}


def accepted_generations(engine):
    path = engine.transport.runtime/'catalog-progress.sqlite3'
    with sqlite3.connect(f'{path.as_uri()}?mode=ro',uri=True) as db:
        result = {}
        for table in ('deep_catalog_heads','deep_snapshot_decisions'):
            exists = db.execute('SELECT 1 FROM sqlite_master WHERE type="table" AND name=?',(table,)).fetchone()
            result[table] = db.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall() if exists else []
    return result


def cursor_position(row):
    fields = ('scope','page','next_page','page_url','next_url','product_ids','magnolia_category',
              'magnolia_category_boundary','magnolia_native_category_id','total_index_hits')
    return {'state':{key:row['state'].get(key) for key in fields},
            **{key:row[key] for key in ('seen_ids','pages_read','status')}}


def assert_coverage(value, *, names, nutrition=1, photos=1):
    assert value == {
        'assortment':{'confirmed':2,'total':2,'total_basis':'source_reported'},
        'price':{'confirmed':1,'total':2},'availability':{'confirmed':0,'total':2},
        'nutrition':{'confirmed':nutrition,'total':2,'bases':{'100g':nutrition,'100ml':0}},
        'exact_name':{'confirmed':names,'total':2},'working_photo':{'confirmed':photos,'total':2},
        'complete_card':{'confirmed':0,'total':2},
    }


@pytest.mark.asyncio
async def test_magnolia_field_sku_selects_the_second_card_and_guards_against_unverified_work(tmp_path,monkeypatch):
    source = FieldSource()
    install_source(monkeypatch,source)
    engine = await new_engine(tmp_path,source)
    endpoint = '/api/catalog-queue/continue'
    try:
        await engine.search(category_request(CATEGORY))
        cursor, = engine.catalog_queue.rows()
        target = catalogue_field_target(CatalogProgress(tmp_path),cursor['state'],CATEGORY)
        assert pending_field_skus(target) == [FIRST,SECOND]
        prices, listing = stored_prices(engine),pass_prices(engine)
        position = cursor_position(cursor)
        body = {'queue_id':cursor['id'],'magnolia_field_limit':1,'magnolia_field_sku':SECOND,
                'expected_last_attempt':cursor['last_attempt'],'max_requests':4,'idle_only':True}
        source.calls.clear()

        async with category_api(engine) as api:
            async def submit(**changes):
                result = (await api.post(endpoint,json={**body,**changes})).raise_for_status().json()
                while result.get('status') == 'running':
                    result = (await api.get('/api/catalog-queue/jobs/'+result['job_id'])).raise_for_status().json()
                return result

            missing_version = {key:value for key,value in body.items() if key != 'expected_last_attempt'}
            assert (await api.post(endpoint,json=missing_version)).status_code == 422
            assert (await api.post(endpoint,json={**body,'magnolia_field_limit':2})).status_code == 422
            assert (await submit(expected_last_attempt=cursor['last_attempt']-1))['status'] == 'cursor_already_advanced'
            assert (await submit(magnolia_field_sku='999'))['status'] == 'magnolia_field_sku_unknown'
            assert source.calls == []

            second = await submit()
            assert second['status'] == 'field_audit_pending'
            assert second['target_sku'] == SECOND and second['target_pending'] is False
            assert second['field_audit']['details_verified'] == second['field_audit']['pending'] == 1
            assert_coverage(second['field_coverage'],names=2,nutrition=0,photos=0)
            assert source.calls == [('POST',SELECTOR+'delivery.php'),('POST',SELECTOR+'regionality.php'),
                                    ('GET','/catalog/moloko_102/')]

            calls = list(source.calls)
            assert (await submit())['status'] == 'magnolia_field_sku_already_checked'
            engine.catalog_queue.pause_source('magnolia',time.time()+3600)
            assert (await submit(magnolia_field_sku=FIRST))['status'] == 'backoff'
            assert source.calls == calls

        assert stored_prices(engine) == prices and pass_prices(engine) == listing
        assert cursor_position(engine.catalog_queue.get(cursor['id'])) == position
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('partial_second', [False, True])
async def test_magnolia_fields_resume_unpriced_sku_after_reopen_without_changing_prices(tmp_path,monkeypatch,partial_second):
    source = FieldSource(partial_second=partial_second)
    install_source(monkeypatch,source)
    original = await new_engine(tmp_path,source)
    try:
        await original.search(category_request(CATEGORY))
        cursor, = original.catalog_queue.rows()
        before_prices, before_pass = stored_prices(original),pass_prices(original)
        before_generations = accepted_generations(original)
        position = cursor_position(cursor)
        assert cursor['status'] == 'complete' and set(cursor['seen_ids']) == {FIRST,SECOND}
        assert len(before_prices) == 1 and before_prices[0][2] == 91
        async with category_api(original) as api:
            first = await submit_fields(api,cursor['id'])
            depth, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        assert first['status'] == 'field_audit_pending'
        assert_coverage(first['field_coverage'],names=2)
        assert depth['field_coverage'] == first['field_coverage'] and isinstance(depth['field_audit'],dict)
        assert depth['field_audit']['details_verified'] == 1
        assert depth['field_audit']['pending'] == 1 and depth['field_audit']['eligible'] == 2
        assert depth['field_audit']['nutrition_labels'] == {
            'partial': 0, 'no_usable_label': 0, 'missing_fields_in_partial': {}}
        assert source.details == ['/catalog/moloko_101/'] and source.photos == [PHOTO_PATH]
        assert stored_prices(original) == before_prices and pass_prices(original) == before_pass
        assert accepted_generations(original) == before_generations
    finally:
        await original.transport.close()

    reopened = await new_engine(tmp_path,source)
    try:
        async with category_api(reopened) as api:
            second = await submit_fields(api,cursor['id'])
            depth, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
            calls = list(source.calls)
            complete = await submit_fields(api,cursor['id'])
        assert second['status'] == complete['status'] == 'field_audit_complete'
        assert_coverage(second['field_coverage'],names=2)
        assert depth['field_coverage'] == second['field_coverage'] and isinstance(depth['field_audit'],dict)
        assert depth['field_audit']['details_verified'] == 2
        assert depth['field_audit']['pending'] == 0 and depth['field_audit']['eligible'] == 2
        assert depth['field_audit']['nutrition_labels'] == second['field_audit']['nutrition_labels'] == {
            'partial': int(partial_second), 'no_usable_label': int(not partial_second),
            'missing_fields_in_partial': {'carbs': 1} if partial_second else {},
        }
        assert source.details == ['/catalog/moloko_101/','/catalog/moloko_102/'] and source.photos == [PHOTO_PATH]
        assert source.calls == calls
        assert cursor_position(reopened.catalog_queue.get(cursor['id'])) == position
        assert stored_prices(reopened) == before_prices and pass_prices(reopened) == before_pass
        assert accepted_generations(reopened) == before_generations
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
async def test_magnolia_photo_budget_resume_and_category_generation_keep_distinct_evidence(tmp_path,monkeypatch):
    source = FieldSource()
    install_source(monkeypatch,source)

    def observations(engine):
        path = engine.transport.runtime/'catalog-progress.sqlite3'
        with sqlite3.connect(f'{path.as_uri()}?mode=ro',uri=True) as db:
            return db.execute('''SELECT pass_key,generation,sku,data FROM magnolia_field_observations
                                 ORDER BY pass_key,generation,sku''').fetchall()

    original = await new_engine(tmp_path,source)
    try:
        await original.search(category_request(CATEGORY))
        cursor, = original.catalog_queue.rows()
        prices, listing = stored_prices(original),pass_prices(original)
        published = accepted_generations(original)
        source.calls.clear()
        async with category_api(original) as api:
            interrupted = await submit_fields(api,cursor['id'],max_requests=3)
            depth, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        assert interrupted['status'] == 'field_audit_pending' and interrupted['stop_reason'] == 'request_budget'
        assert_coverage(depth['field_coverage'],names=2,photos=0)
        assert depth['field_audit']['details_verified'] == 1 and depth['field_audit']['pending'] == 2
        assert source.calls == [('POST',SELECTOR+'delivery.php'),('POST',SELECTOR+'regionality.php'),
                                ('GET','/catalog/moloko_101/')]
        pending, = observations(original)
        old_fields = json.loads(pending[3])
        assert old_fields['nutrition']['fat'] == 0 and old_fields['photo']['state'] == 'pending'
        assert stored_prices(original) == prices and pass_prices(original) == listing
        assert accepted_generations(original) == published
    finally:
        await original.transport.close()

    reopened = await new_engine(tmp_path,source)
    try:
        source.calls.clear()
        async with category_api(reopened) as api:
            resumed = await submit_fields(api,cursor['id'],max_requests=3)
            depth, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
            assert resumed['status'] == 'field_audit_pending'
            assert_coverage(depth['field_coverage'],names=2)
            assert depth['field_audit']['details_verified'] == 1 and depth['field_audit']['pending'] == 1
            assert source.calls == [('POST',SELECTOR+'delivery.php'),('POST',SELECTOR+'regionality.php'),
                                    ('GET',PHOTO_PATH)]
            old_generation = observations(reopened)
            completed = json.loads(old_generation[0][3])
            assert completed['observed_at'] == old_fields['observed_at']
            assert completed['nutrition'] == old_fields['nutrition'] and completed['photo']['state'] == 'working'
            assert stored_prices(reopened) == prices and pass_prices(reopened) == listing
            assert accepted_generations(reopened) == published

            current = reopened.catalog_queue.get(cursor['id'])
            reopened.catalog_queue.restart_paged_index(SearchRequest.model_validate(current['request']),current['state'])
            reset = reopened.catalog_queue.get(cursor['id'])
            fresh, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
            assert fresh['unique_products_read'] == 0 and fresh['field_audit']['details_verified'] == 0
            assert fresh['field_coverage']['nutrition']['confirmed'] == fresh['field_coverage']['working_photo']['confirmed'] == 0
            assert observations(reopened) == old_generation

            source.calls.clear()
            await continue_category(api,reset)
            fresh, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        assert fresh['started_at'] != pending[1]
        assert_coverage(fresh['field_coverage'],names=2,nutrition=0,photos=0)
        assert fresh['field_audit']['details_verified'] == 0 and fresh['field_audit']['pending'] == 2
        assert source.details == [] and source.photos == []
        assert observations(reopened) == old_generation
        assert accepted_generations(reopened) == published
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
async def test_magnolia_photo_rate_limit_keeps_label_and_blocks_next_audit_after_reopen(tmp_path,monkeypatch):
    source = FieldSource(photo_status=429)
    install_source(monkeypatch,source)
    original = await new_engine(tmp_path,source)
    try:
        await original.search(category_request(CATEGORY))
        cursor, = original.catalog_queue.rows()
        prices = stored_prices(original)
        async with category_api(original) as api:
            blocked = await submit_fields(api,cursor['id'],limit=2)
            depth, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        assert blocked['status'] == 'rate_limited'
        assert_coverage(depth['field_coverage'],names=2,photos=0)
        assert depth['field_audit']['details_verified'] == 1
        assert source.details == ['/catalog/moloko_101/'] and source.photos == [PHOTO_PATH]
        assert 'private-denial-body' not in json.dumps(depth)
        assert stored_prices(original) == prices
        calls = list(source.calls)
    finally:
        await original.transport.close()
    reopened = await new_engine(tmp_path,source)
    try:
        async with category_api(reopened) as api:
            paused = await submit_fields(api,cursor['id'],limit=2)
        assert paused['status'] == 'backoff' and source.calls == calls
        assert stored_prices(reopened) == prices
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('limit',[0,13])
async def test_magnolia_field_limit_is_bounded_before_retailer_access(tmp_path,monkeypatch,limit):
    source = FieldSource()
    install_source(monkeypatch,source)
    engine = await new_engine(tmp_path,source)
    try:
        async with category_api(engine) as api:
            response = await api.post('/api/catalog-queue/continue',json={
                'queue_id':'unused','magnolia_field_limit':limit,
            })
        assert response.status_code == 422 and source.calls == []
    finally:
        await engine.transport.close()
