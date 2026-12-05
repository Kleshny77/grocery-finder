import asyncio
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from grocery.budget import BudgetClient
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.magnolia import BASE, SELECTOR, Magnolia
from tests.test_magnolia_category import (ANCESTRY, CATEGORY, MENU, OTHER_CATEGORY, PARENT_CATEGORY,
                                         category_api, category_context_response, category_page, continue_category, next_page)
from tests.test_magnolia_category_plan import submit_magnolia_plan


PATHS = (CATEGORY,OTHER_CATEGORY,PARENT_CATEGORY)


class BatchSource:
    def __init__(self):
        self.calls = []
        self.denied_path = None
        self.refresh = False

    def handle(self, request):
        path = request.url.path
        self.calls.append(path)
        if response := category_context_response(request):
            return response
        if path == self.denied_path:
            return httpx.Response(429,headers={'Retry-After':'3600'})
        variant, price, title = {
            CATEGORY: (101,91,'Молоко'),
            OTHER_CATEGORY: (102,92,'Сливки'),
            PARENT_CATEGORY: (103,93,ANCESTRY[1]['title']),
        }[path]
        count, navigation = '1 товар', ''
        sku = variant
        if self.refresh:
            sku += 10
            price += 10
            if path==CATEGORY:
                count = '2 товара'
                if request.url.params.get('PAGEN_1')=='2':
                    sku += 10
                else:
                    navigation = next_page(CATEGORY,2)
        body = category_page((sku,),price=price,count=count,title=title,native_id=variant,navigation=navigation)
        return httpx.Response(200,text=body)


async def batch_entries(api, engine):
    plan = await submit_magnolia_plan(api,list(PATHS))
    return [{'queue_id':category['queue_id'],
             'expected_last_attempt':engine.catalog_queue.get(category['queue_id'])['last_attempt']}
            for category in plan['categories']]


async def submit_batch(api, entries, max_requests=10):
    async def submit():
        response = await api.post('/api/catalog-queue/continue',json={
            'magnolia_batch':entries,'max_requests':max_requests,
        })
        reply = response.raise_for_status().json()
        while reply.get('status')=='running':
            reply = (await api.get('/api/catalog-queue/jobs/'+reply['job_id'])).raise_for_status().json()
        return reply
    return await asyncio.wait_for(submit(),10)


@pytest.mark.asyncio
@pytest.mark.parametrize(('fault','requests','status','complete'), [
    (None,7,'magnolia_batch_complete',3),
    ('denied',6,'rate_limited',1),
    ('budget',6,'request_budget',2),
])
async def test_magnolia_batch_keeps_each_proof_and_stops_before_another_read(
        tmp_path,monkeypatch,fault,requests,status,complete):
    source = BatchSource()
    if fault=='denied':
        source.denied_path = OTHER_CATEGORY
    monkeypatch.setattr(Magnolia,'client',lambda _:BudgetClient(
        base_url=BASE,transport=httpx.MockTransport(source.handle),follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            entries = await batch_entries(api,engine)
            source.calls.clear()
            result = await submit_batch(api,entries,max_requests=6 if fault=='budget' else 10)
            assert result['status']==status and result['pages_read']==complete
            assert not result['full_assortment_verified'] and result['request_budget']['used']==requests
            assert source.calls[:5]==['/',MENU,SELECTOR+'delivery.php',SELECTOR+'regionality.php',CATEGORY]
            assert source.calls[5:]==([OTHER_CATEGORY,PARENT_CATEGORY] if fault is None else [OTHER_CATEGORY])
            assert [row['queue_id'] for row in result['category_results'][:complete]]==[
                entry['queue_id'] for entry in entries[:complete]]
            for i,entry in enumerate(entries):
                row = engine.catalog_queue.get(entry['queue_id'])
                saving = CatalogProgress(tmp_path).saved_magnolia_category('9',row['state']['query'],PATHS[i])
                if i<complete:
                    assert row['status']=='complete' and row['seen_ids']==[str(101+i)]
                    assert saving['sku_prices'][str(101+i)]['price_rub']==91+i
                else:
                    assert row['pages_read']==0 and saving is None
            if fault=='denied':
                assert result['stop_queue_id']==entries[1]['queue_id']
                assert result['retry_after']>time.time()+3500
                assert engine.catalog_queue.source_retry_after('magnolia')==result['retry_after']
            if fault is None:
                again = await submit_batch(api,entries)
                assert all(row['status']=='cursor_already_advanced' for row in again['category_results'])
                assert again['request_budget']['used']==0 and len(source.calls)==7
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_batch_refuses_cross_branch_before_contacting_source(tmp_path,monkeypatch):
    source = BatchSource()
    monkeypatch.setattr(Magnolia,'client',lambda _:BudgetClient(
        base_url=BASE,transport=httpx.MockTransport(source.handle),follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            entries = await batch_entries(api,engine)
            entry = entries[1]
            row = engine.catalog_queue.get(entry['queue_id'])
            row['state']['store']['id'] = 'another-store'
            with closing(sqlite3.connect(engine.catalog_queue.path)) as db,db:
                db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(row),entry['queue_id']))
            source.calls.clear()
            result = await submit_batch(api,entries)
            assert result['status']=='magnolia_batch_scope_mismatch'
            assert result['pages_read']==0 and result['request_budget']['used']==0
            assert source.calls==[]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_batches_refresh_each_accepted_snapshot_independently(tmp_path,monkeypatch):
    source = BatchSource()
    monkeypatch.setattr(Magnolia,'client',lambda _:BudgetClient(
        base_url=BASE,transport=httpx.MockTransport(source.handle),follow_redirects=True))
    engine = Engine(tmp_path)
    catalog = CatalogProgress(tmp_path)
    try:
        async with category_api(engine) as api:
            old_start = time.time()-25*3600
            with monkeypatch.context() as old_clock:
                clock = SimpleNamespace(time=lambda:old_start)
                old_clock.setattr('grocery.catalog_queue.time',clock)
                old_clock.setattr('grocery.continuation.time',clock)
                old_clock.setattr('grocery.magnolia.now',lambda:datetime.fromtimestamp(old_start,timezone.utc).isoformat())
                original_entries = await batch_entries(api,engine)
                old = await submit_batch(api,original_entries[:2])
            assert old['status']=='magnolia_batch_complete' and old['pages_read']==2
            first = engine.catalog_queue.get(original_entries[0]['queue_id'])
            second = engine.catalog_queue.get(original_entries[1]['queue_id'])
            original = catalog.saved_magnolia_category('9',first['state']['query'],CATEGORY)
            source.refresh = True
            source.calls.clear()
            refreshed = await submit_batch(api,[{'queue_id':row['id'],'expected_last_attempt':row['last_attempt']}
                                                for row in (first,second)])
            assert refreshed['status']=='magnolia_batch_complete' and refreshed['request_budget']['used']==6
            assert source.calls[:5]==['/',MENU,SELECTOR+'delivery.php',SELECTOR+'regionality.php',CATEGORY]
            assert source.calls[5:]==[OTHER_CATEGORY]
            assert catalog.saved_magnolia_category('9',first['state']['query'],CATEGORY)==original
            assert catalog.saved_magnolia_category('9',second['state']['query'],OTHER_CATEGORY)['ids']==['112']

            pending = engine.catalog_queue.get(first['id'])
            assert pending['state']['magnolia_refresh']['from_started_at']==original['started_at']
            assert (await continue_category(api,pending))['continuation']['pages_read']==1
            assert catalog.saved_magnolia_category('9',first['state']['query'],CATEGORY)['ids']==['111','121']
    finally:
        await engine.transport.close()
