import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from grocery.background_maintenance import prepare_catalog_attempt, select_cursor
from grocery.budget import BudgetClient
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import magnolia_refresh_due
from grocery.engine import Engine
from grocery.magnolia import BASE, Magnolia
from tests.test_magnolia_category import (CATEGORY, LAST_PAGE, OTHER_CATEGORY, category_api, category_context_response,
                                         category_page, continue_category, next_page)
from tests.test_magnolia_category_plan import submit_magnolia_plan


def saved_category(engine, row):
    return CatalogProgress(engine.transport.runtime).saved_magnolia_category(
        '9', row['state']['query'], CATEGORY)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', [None,'denied','unknown_total'])
async def test_magnolia_overdue_refresh_keeps_old_snapshot_until_last_page(tmp_path, monkeypatch, fault):
    fresh_listing = False
    reads = []

    def upstream(request):
        if response := category_context_response(request):
            return response
        assert request.url.path == CATEGORY and request.method == 'GET'
        page = int(request.url.params.get('PAGEN_1', '1'))
        reads.append(page)
        if not fresh_listing:
            assert page == 1
            body = category_page((101,102),price=91,count='2 товара',native_id=394,navigation='')
        elif page == 1:
            body = category_page((101,103),price=105,count=None if fault=='unknown_total' else '3 товара',native_id=394,
                                 navigation=next_page(CATEGORY,2))
        elif fault=='denied':
            return httpx.Response(429,headers={'Retry-After':'3600'})
        else:
            assert page == 2
            body = category_page((104,),price=110,count=None if fault=='unknown_total' else '3 товара',
                                 native_id=394,navigation=LAST_PAGE)
        return httpx.Response(200,text=body)

    monkeypatch.setattr(Magnolia,'client',lambda _:BudgetClient(
        base_url=BASE,transport=httpx.MockTransport(upstream),follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            old_start = time.time() - 25*3600
            with monkeypatch.context() as old_clock:
                clock = SimpleNamespace(time=lambda:old_start)
                old_clock.setattr('grocery.catalog_queue.time',clock)
                old_clock.setattr('grocery.continuation.time',clock)
                old_clock.setattr('grocery.magnolia.now',lambda:datetime.fromtimestamp(old_start,timezone.utc).isoformat())
                plan = await submit_magnolia_plan(api,[CATEGORY,OTHER_CATEGORY])
                ids = {category['path']:category['queue_id'] for category in plan['categories']}
                await continue_category(api,engine.catalog_queue.get(ids[CATEGORY]))
            completed = engine.catalog_queue.get(ids[CATEGORY])
            assert completed['status'] == 'complete'
            original = saved_category(engine,completed)
            assert original['complete'] and original['ids'] == ['101','102']
            assert magnolia_refresh_due(completed) == old_start + 24*3600
            rows = engine.catalog_queue.rows()
            assert select_cursor(rows,{}, {},now=time.time())['id'] == ids[OTHER_CATEGORY]
            assert select_cursor(rows,{}, {},now=time.time(),magnolia_refresh_slot=True)['id'] == completed['id']
            plan = prepare_catalog_attempt(tmp_path,{})
            assert plan['request']['queue_id'] == completed['id']
            assert plan['request']['max_pages'] == 1 and plan['request']['max_requests'] == 6

            fresh_listing = True
            result = await continue_category(api,completed)
            assert result['continuation']['pages_read'] == 1
            assert saved_category(engine,completed) == original
            pending = engine.catalog_queue.get(completed['id'])
            refresh = pending['state']['magnolia_refresh']
            assert pending['state']['next_page'] == 2 and refresh['from_started_at'] == original['started_at']
            observed = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
            current, = [row for row in observed if row.get('published_category',{}).get('path')==CATEGORY]
            assert current['unique_products_read'] == 2 and current['started_at'] == original['started_at']
            assert current['refresh_pending']['generation'] == refresh['generation']
            assert current['refresh_pending']['observed_skus'] == 2

            stale = await continue_category(api,completed)
            assert stale['status'] == 'cursor_already_advanced' and reads == [1,1]
            tail = await continue_category(api,pending)
            assert reads == [1,1,1,2]
            if fault=='denied':
                assert tail['status'] == 'rate_limited'
                assert saved_category(engine,completed) == original
                assert engine.catalog_queue.get(completed['id'])['status'] == 'paused'
                retry = await continue_category(api,engine.catalog_queue.get(completed['id']))
                assert retry['status'] == 'backoff' and reads == [1,1,1,2]
            elif fault=='unknown_total':
                assert tail['continuation']['pages_read'] == 1
                assert saved_category(engine,completed) == original
                terminal = engine.catalog_queue.get(completed['id'])
                assert terminal['status'] == 'complete' and magnolia_refresh_due(terminal)>time.time()
                observed = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
                current, = [row for row in observed if row.get('published_category',{}).get('path')==CATEGORY]
                assert current['refresh_pending']['ended_without_publication'] is True
            else:
                assert tail['continuation']['pages_read'] == 1
                published = saved_category(engine,completed)
                assert published['complete'] and published['ids'] == ['101','103','104']
                assert published['started_at'] != original['started_at']
                assert published['sku_prices']['101']['price_rub'] == 105
                assert published['sku_prices']['104']['price_rub'] == 110
                assert '102' not in published['sku_prices']
                catalog = CatalogProgress(engine.transport.runtime)
                assert catalog.archived_magnolia_pass('9',completed['state']['query'],CATEGORY,original['started_at']) == {
                    key:value for key,value in original.items() if key!='sku_fields'}
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_menu_cursor_survives_generic_completed_cursor_limit(tmp_path, monkeypatch):
    def upstream(request):
        if response := category_context_response(request):
            return response
        assert request.url.path in {CATEGORY,OTHER_CATEGORY}
        body = category_page((101,),price=91,count='1 товар',native_id=394,navigation='',
                             title='Молоко' if request.url.path==CATEGORY else 'Сливки')
        return httpx.Response(200,text=body)

    monkeypatch.setattr(Magnolia,'client',lambda _:BudgetClient(
        base_url=BASE,transport=httpx.MockTransport(upstream),follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            plan = await submit_magnolia_plan(api,[CATEGORY,OTHER_CATEGORY])
            ids = {category['path']:category['queue_id'] for category in plan['categories']}
            await continue_category(api,engine.catalog_queue.get(ids[CATEGORY]))
            with closing(sqlite3.connect(engine.catalog_queue.path)) as db,db:
                inert = json.dumps({'source':'dixy','status':'complete','unresolved_ids':[]})
                db.executemany('INSERT INTO cursors VALUES (?,?,?)',
                               ((f'inert-{row}',inert,time.time()) for row in range(501)))
                db.execute('UPDATE cursors SET updated=0 WHERE id=?',(ids[CATEGORY],))
            await continue_category(api,engine.catalog_queue.get(ids[OTHER_CATEGORY]))
            assert engine.catalog_queue.get(ids[CATEGORY])['status'] == 'complete'
            with closing(sqlite3.connect(engine.catalog_queue.path)) as db:
                assert db.execute("SELECT COUNT(*) FROM cursors WHERE id LIKE 'inert-%'").fetchone()[0] == 500
    finally:
        await engine.transport.close()
