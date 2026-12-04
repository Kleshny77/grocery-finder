import asyncio
from pathlib import Path
import pytest
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest,now
from grocery.worker_limit import catalog_slot
from grocery.deal_watch import Ledger
from tests.test_deal_watch import offer
from grocery.wishlist import Wishlist,WishlistRefreshRequest,key_of


@pytest.mark.asyncio
async def test_wishlist_resumes_after_restart_without_rechecking_saved_chunk(tmp_path,monkeypatch):
    from grocery.budget import consume
    from tests.test_shopping_workflow import item
    state=Wishlist(tmp_path)
    rows=[item().model_copy(update={'id':str(i)}).model_dump() for i in range(21)]
    token=state.register('resume',rows,'Желаемое')
    state.import_selection('resume',token,[key_of(o) for o in rows],1)
    interrupted=asyncio.Event()
    calls=[]

    async def refresh(engine, items, req, *, budget_seconds):
        consume()
        calls.append([o.id for o in items])
        if len(calls)==2:
            interrupted.set()
            await asyncio.Event().wait()
        return {'items':[{'current':o.model_copy(update={'observed_at':now()}).model_dump(),
                          'status':'refreshed','checked_at':now()} for o in items]}

    monkeypatch.setattr('grocery.wishlist.refresh',refresh)
    options={'storage_path':tmp_path/'jobs.sqlite3','resume_model':WishlistRefreshRequest}
    request=WishlistRefreshRequest(query='Желаемое',max_requests=10,budget_seconds=30,preserve_choices=True)
    first=SearchJobs(lambda req:state.check(None,preserve_choices=req.preserve_choices),**options)
    started=await first.start(request,wait_seconds=0)
    await asyncio.wait_for(interrupted.wait(),2)
    await first.close()
    resumed=SearchJobs(lambda req:Wishlist(tmp_path).check(None,preserve_choices=req.preserve_choices),**options)
    resumed.recover()
    try:
        result=await resumed.poll(started['job_id'],wait_seconds=2)
        assert result['resumed'] and result['check_summary']['read']==21
        assert result['request_budget']['used']==3
        assert [len(c) for c in calls]==[20,1,1] and calls[1]==calls[2] and not set(calls[0])&set(calls[2])
    finally:
        await resumed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_position", [False, True])
async def test_resumed_cursor_does_not_consume_a_second_page_after_commit(tmp_path,monkeypatch,same_position):
    from fastapi import FastAPI
    import httpx
    from grocery.engine import Engine
    from grocery.shopping_api import install
    from tests.test_shopping_workflow import item
    engine=Engine(tmp_path)
    req=SearchRequest(query='кола')
    state={'source':'pyaterochka','store':item().store.model_dump(),'query':'кола','offset':0,
           'next_offset':10,'limit':10,'product_ids':['a']}
    queue=engine.catalog_queue
    first=queue.record(req,state)
    saved=asyncio.Event()
    calls=[]

    async def more(*args, expected_last_attempt):
        assert args[-1].max_pages==3
        assert expected_last_attempt==first['last_attempt']
        calls.append(True)
        if same_position:
            queue.record(req,{**state,'product_ids':['b']},advance=True,restart_index=True)
        else:
            queue.record(req,{**state,'offset':10,'next_offset':20,'product_ids':['b']},advance=True)
        saved.set()
        await asyncio.Event().wait()

    monkeypatch.setattr('grocery.shopping_api.more',more)
    primary=FastAPI()
    install(primary,engine,SearchJobs(engine.search))
    after=FastAPI()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=primary),base_url='http://test') as client:
            response=await client.post('/api/catalog-queue/continue',json={'queue_id':first['id'],'max_pages':3})
            started=response.json()
        await asyncio.wait_for(saved.wait(),2)
        await primary.state.cursor_jobs.close()
        install(after,engine,SearchJobs(engine.search))
        after.state.cursor_jobs.recover()
        result=await after.state.cursor_jobs.poll(started['job_id'],wait_seconds=2)
        assert result['status']=='cursor_already_advanced'
        assert result['next_position']==(10 if same_position else 20)
        assert len(calls)==1
    finally:
        await primary.state.cursor_jobs.close()
        if hasattr(after.state,'cursor_jobs'):
            await after.state.cursor_jobs.close()
        await engine.transport.close()


def checkpoint_state(source, stamp, page, sku):
    state = {'source': source, 'query': 'кола', 'read_at': stamp,
             'product_ids': [sku], 'processed_product_ids': [sku], 'unresolved_product_ids': []}
    if source == 'ozon_fresh':
        state['selected_address'] = 'Москва, Тестовая улица, 11 корпус 3'
    else:
        state['store'] = {'id': 'branch', 'address': 'Москва, Тестовая улица, 11 корпус 3'}
    if source in {'ozon_fresh', 'perekrestok'}:
        state.update(page=page, next_page=page + 1, detail_offset=0, next_detail_offset=0)
    else:
        state.update(offset=page - 1, next_offset=page, total_index_hits=10)
    return state


def checkpoint_tables(queue):
    import sqlite3
    with sqlite3.connect(queue.path) as db:
        return {name: db.execute('SELECT * FROM ' + name + ' ORDER BY rowid').fetchall()
                for name in ('cursors', 'catalog_batches', 'catalog_observations')}


@pytest.mark.parametrize('source', ['ozon_fresh', 'perekrestok', 'pyaterochka', 'dixy', 'lenta'])
@pytest.mark.parametrize('pages_read,error,restart', [(1, None, False), (0, 'rate_limited', False), (0, None, True)])
def test_stale_checkpoint_cannot_rewind_queue_status_or_append_price_projections(
        tmp_path, monkeypatch, source, pages_read, error, restart):
    from grocery.catalog_queue import CatalogQueue
    from grocery.models import Offer, SourceResult, Store

    clock = [1800000200.0]
    monkeypatch.setattr('grocery.catalog_queue.time.time', lambda: clock[0])
    queue = CatalogQueue(tmp_path)
    monkeypatch.setattr(queue, 'project_depth', lambda: None)
    monkeypatch.setattr(queue, 'project_observations', lambda: None)
    request = SearchRequest(query='кола')
    current = checkpoint_state(source, clock[0] - 10, 2, 'current')
    fresh_offer = Offer(id='current', source=source, name='Напиток 1 л', price_rub=90,
        fulfillment='delivery_candidate' if source == 'ozon_fresh' else 'pickup',
        catalog_context_verified=source == 'ozon_fresh', catalog_verified_address=current.get('selected_address'),
        store=Store(**current['store'], name=source) if 'store' in current else None,
        store_context_verified='store' in current)
    saved = queue.record(request, current, advance=True, offers=[fresh_offer],
                         observation=(request, SourceResult(source=source, status='ok', offers=[fresh_offer])))
    before = checkpoint_tables(queue)
    if source != 'ozon_fresh':
        assert queue.batches()[0]['offers'][0]['price_rub'] == 90
    clock[0] += 10
    stale = checkpoint_state(source, current['read_at'] - 60, 1, 'stale')
    stale['unresolved_product_ids'] = ['stale']
    if restart:
        stale.update(next_page=1) if 'page' in stale else stale.update(next_offset=0)
    elif not error:
        stale.update(next_page=None) if 'page' in stale else stale.update(next_offset=None)
    old_offer = fresh_offer.model_copy(update={'id': 'stale', 'price_rub': 1})
    result = queue.record(request, stale, advance=True, pages_read=pages_read, error=error, restart_index=restart,
        offers=[old_offer], observation=(request, SourceResult(source=source, status='ok', offers=[old_offer])))
    assert result == saved
    assert checkpoint_tables(queue) == before
    assert queue.get(saved['id'])['state'] == saved['state']


@pytest.mark.parametrize('source', ['ozon_fresh', 'perekrestok', 'pyaterochka', 'dixy', 'lenta'])
def test_current_zero_page_failure_can_pause_cursor_then_new_read_can_advance(tmp_path, monkeypatch, source):
    from grocery.catalog_queue import CatalogQueue

    clock = [1800000200.0]
    monkeypatch.setattr('grocery.catalog_queue.time.time', lambda: clock[0])
    queue = CatalogQueue(tmp_path)
    request = SearchRequest(query='кола')
    current = checkpoint_state(source, clock[0] - 10, 2, 'current')
    saved = queue.record(request, current, advance=True)
    batches = queue.batches()
    clock[0] += 10
    paused = queue.record(request, current, advance=True, pages_read=0, error='time_limit')
    assert paused['status'] == 'paused' and paused['last_error'] == 'time_limit'
    assert paused['state'] == saved['state'] and paused['seen_ids'] == saved['seen_ids']
    assert queue.batches() == batches
    fresh = checkpoint_state(source, clock[0], 3, 'next')
    resumed = queue.record(request, fresh, advance=True)
    assert resumed['status'] == 'pending' and resumed['last_error'] is None
    assert resumed['state']['read_at'] == clock[0] and resumed['seen_ids'] == ['current', 'next']


@pytest.mark.parametrize('source', ['ozon_fresh', 'perekrestok', 'dixy', 'lenta'])
def test_explicit_restart_establishes_new_read_boundary_for_late_pre_restart_reply(tmp_path, monkeypatch, source):
    from grocery.catalog_queue import CatalogQueue

    clock = [1800000200.0]
    monkeypatch.setattr('grocery.catalog_queue.time.time', lambda: clock[0])
    queue = CatalogQueue(tmp_path)
    request = SearchRequest(query='кола')
    previous = checkpoint_state(source, clock[0], 2, 'previous')
    saved = queue.record(request, previous, advance=True)
    clock[0] += 10
    restart = (queue.restart_offset_index if source in {'dixy', 'lenta'} else queue.restart_paged_index)(request, saved['state'])
    current = queue.get(saved['id'])
    assert restart['read_at'] == clock[0] and current['seen_ids'] == []
    before = checkpoint_tables(queue)
    clock[0] += 10
    late = checkpoint_state(source, previous['read_at'], 3, 'late')
    queue.record(request, late, advance=True)
    assert checkpoint_tables(queue) == before
    first = checkpoint_state(source, clock[0], 1, 'first')
    resumed = queue.record(request, first, advance=True)
    assert resumed['state']['read_at'] == clock[0] and resumed['seen_ids'] == ['first']


def test_legacy_cursor_without_read_at_uses_its_saved_attempt_time(tmp_path, monkeypatch):
    import json
    import sqlite3
    from grocery.catalog_queue import CatalogQueue

    clock = [1800000200.0]
    monkeypatch.setattr('grocery.catalog_queue.time.time', lambda: clock[0])
    queue = CatalogQueue(tmp_path)
    request = SearchRequest(query='кола')
    current = checkpoint_state('ozon_fresh', clock[0], 2, 'current')
    saved = queue.record(request, current, advance=True)
    del saved['state']['read_at']
    with sqlite3.connect(queue.path) as db:
        db.execute('UPDATE cursors SET data=? WHERE id=?', (json.dumps(saved), saved['id']))
    before = checkpoint_tables(queue)
    stale = checkpoint_state('ozon_fresh', clock[0] - 60, 1, 'stale')
    queue.record(request, stale, advance=True, pages_read=0, error='time_limit')
    assert checkpoint_tables(queue) == before


@pytest.mark.asyncio
async def test_excluded_channel_history_is_separate_in_queue_routes(tmp_path):
    import json
    import sqlite3
    import httpx
    from fastapi import FastAPI
    from grocery.catalog_progress import CatalogProgress
    from grocery.engine import Engine
    from grocery.shopping_api import install
    from tests.test_shopping_workflow import item

    engine=Engine(tmp_path)
    jobs=SearchJobs(engine.search)
    app=FastAPI()
    install(app,engine,jobs)
    queue=engine.catalog_queue
    store=item().store.model_dump()
    req=SearchRequest(query='кола')
    state={'source':'pyaterochka','store':store,'query':'кола','sales_channel':'direct',
           'offset':0,'next_offset':10,'limit':10,'product_ids':['a']}
    active=queue.record(req,state)
    legacy={**active,'id':'legacy-eda','state':{**active['state'],'sales_channel':'yandex_eda'}}
    with sqlite3.connect(queue.path) as db:
        db.execute('INSERT INTO cursors VALUES(?,?,?)',(legacy['id'],json.dumps(legacy),active['last_attempt']))
    CatalogProgress(tmp_path).record('pyaterochka',store,'yandex_eda','кола',['legacy'],total=1,complete=True)
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            response=(await client.get('/api/catalog-progress')).raise_for_status().json()
            assert response['excluded_history']=={'passes':1,'cursors':1}
            assert [r['queue_id'] for r in response['pending_reads']]==[active['id']]
            assert all(p['channel']!='yandex_eda' for p in response['passes'])
            current=(await client.get('/api/catalog-queue')).raise_for_status().json()
            assert current['excluded_cursor_count']==1 and [r['id'] for r in current['cursors']]==[active['id']]
            result=(await client.post('/api/catalog-queue/continue',json={'queue_id':legacy['id']})).raise_for_status().json()
            if result.get('status')=='running':
                result=await app.state.cursor_jobs.poll(result['job_id'],wait_seconds=2)
            assert result['status']=='excluded_channel'
        assert queue.get(legacy['id'])['state']['sales_channel']=='yandex_eda'
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_result_survives_new_manager_and_running_calls_join(tmp_path,monkeypatch):
    calls=[]
    async def work(req):calls.append(1);await asyncio.sleep(.01);return {'status':'complete','items':[1]}
    path=tmp_path/'jobs.sqlite3';a=SearchJobs(work,storage_path=path)
    persist=a._store
    attempts=[]

    def store(job_id,state,data,**kwargs):
        if state=='finished':
            attempts.append(job_id)
            if len(attempts)==1:
                return False
        return persist(job_id,state,data,**kwargs)

    monkeypatch.setattr(a,'_store',store)
    req=SearchRequest(query='кола')
    first=await a.start(req,wait_seconds=0);again=await a.start(req,wait_seconds=0)
    assert first['job_id']==again['job_id']
    assert (await a.poll(first['job_id'],wait_seconds=2))['items']==[1]
    assert attempts==[first['job_id']]*2
    b=SearchJobs(work,storage_path=path)
    assert (await b.poll(first['job_id'],wait_seconds=0))['items']==[1]
    assert len(calls)==1
    await a.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('price_proof', ['verified', 'wrong_store', 'stale', 'cached', 'missing_article'])
async def test_price_retry_job_keeps_completed_catalog_cursor_and_resumes_safely(tmp_path, monkeypatch, price_proof):
    import httpx
    from fastapi import FastAPI
    from grocery.continuation import DixyNative, retry_prices
    from grocery.engine import Engine
    from grocery.models import SourceResult, now
    from grocery.progress import current_progress
    from grocery.shopping_api import install
    from tests.test_shopping_workflow import item

    engine=Engine(tmp_path)
    app=FastAPI()
    jobs=SearchJobs(engine.search)
    install(app,engine,jobs)
    offer=item().model_copy(update={'id':'resolved','source':'dixy','sales_channel':'dixy_web_store'})
    state={'source':'dixy','store':offer.store.model_dump(),'query':'творог',
           'sales_channel':'dixy_web_store','offset':0,'next_offset':None,'limit':10,'total_index_hits':3,
           'product_ids':['resolved','still-missing','later'],'unresolved_product_ids':['resolved','still-missing','later']}
    row=engine.catalog_queue.record(SearchRequest(query='творог'),state)
    calls=[]

    async def read(self, request):
        assert self.target_ids=={offer.store.id}
        assert self.price_retry_ids=={'resolved','still-missing','later'}
        assert self.continuation_state['next_offset']==0
        calls.append(True)
        fresh = offer.model_copy(update={
            'observed_at': '2026-01-01T10:00:00+00:00' if price_proof=='stale' else now(),
            'metrics': {} if price_proof=='missing_article' else {'catalog_read':{'network_index_article':'resolved'}},
            'store': offer.store.model_copy(update={'id':'wrong'}) if price_proof=='wrong_store' else offer.store,
        })
        return SourceResult(source='dixy',status='partial',offers=[fresh],cache_hit=price_proof=='cached',browser_evidence={
            'price_retry':{'attempted_ids':['resolved','still-missing'],'unresolved_ids':['still-missing'],
                           'next_offset':10,'stop_reason':None},
        })

    monkeypatch.setattr(DixyNative,'search',read)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            before=(await client.get('/api/catalog-progress')).json()
            pending,=before['pending_reads']
            assert pending['can_retry_prices'] and pending['unresolved_products']==3
            start=(await client.post('/api/catalog-queue/continue',json={'queue_id':row['id'],'retry_prices':True})).json()
            result=(await client.get('/api/catalog-queue/jobs/'+start['job_id'])).json()
            assert result['status']=='price_retry_finished'
            verified = price_proof=='verified'
            assert (result['checked'],result['confirmed'],result['remaining'])==(2,int(verified),3-int(verified))
            assert bool(result.get('search_id')) is verified
            if not verified:
                assert result['reasons']=={'price_evidence_missing':1}
        saved=engine.catalog_queue.get(row['id'])
        assert saved['status']=='complete' and saved['state']['next_offset'] is None
        assert saved['pages_read']==row['pages_read'] and saved['last_attempt']==row['last_attempt']
        assert saved['unresolved_ids']==(['later','still-missing'] if verified else ['later','resolved','still-missing'])
        if not verified:
            assert saved['unresolved_reasons']['resolved']=='price_evidence_missing'
            assert all(batch['offers']==[] for batch in engine.catalog_queue.batches())
        token=current_progress.set({'price_retry_origin':[row['last_attempt'],None]})
        try:
            repeated=await retry_prices(engine,row['id'],45)
            assert repeated['checked_at']==result['checked_at'] and calls==[True]
        finally:
            current_progress.reset(token)
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


def test_dixy_price_retries_slow_down_only_after_an_unproductive_sweep(tmp_path):
    from grocery.catalog_queue import CatalogQueue, price_retry_backoff
    from grocery.models import Offer, SourceResult, Store

    queue = CatalogQueue(tmp_path)
    state = {'source':'dixy','store':{'id':'one','address':'Дом 1'},'query':'творог',
             'sales_channel':'dixy_web_store','offset':0,'next_offset':None,'limit':10,
             'total_index_hits':3,'product_ids':['a','b','c'],'unresolved_product_ids':['a','b','c']}
    row = queue.record(SearchRequest(query='творог'),state)

    def finish(attempted, unresolved, next_offset, *, reason=None):
        returned = [
            Offer(id=sku, source='dixy', sales_channel='dixy_web_store', name='Творог 180 г', price_rub=49.99,
                  fulfillment='pickup', store=Store(id='one', name='Дикси', address='Дом 1'), store_context_verified=True,
                  metrics={'catalog_read': {'network_index_article': sku}})
            for sku in attempted if sku not in unresolved
        ]
        return queue.finish_price_retry(queue.get(row['id']),{
            'attempted_ids':attempted,'unresolved_ids':unresolved,
            'next_offset':next_offset,'stop_reason':reason,
        },observation=(SearchRequest(query='творог'), SourceResult(source='dixy',status='partial',offers=returned)))

    first = finish(['a'],[],10)
    assert first['confirmed_in_sweep'] == 1 and not price_retry_backoff(first)
    end = finish(['b'],['b'],None)
    assert end['dry_sweeps'] == 0 and end['retry_after'] - end['checked_at'] == 900
    stopped = finish([],[],0,reason='time_limit')
    assert stopped['dry_sweeps'] == 0 and not price_retry_backoff(stopped)
    first_dry = finish(['b'],['b'],None)
    second_dry = finish(['c'],['c'],None)
    assert first_dry['dry_sweeps'] == 1 and price_retry_backoff(first_dry)-first_dry['checked_at'] == 3600
    assert second_dry['dry_sweeps'] == 2 and price_retry_backoff(second_dry)-second_dry['checked_at'] == 7200
    blocked = finish([],[],0,reason='needs_login')
    assert price_retry_backoff(blocked)-blocked['checked_at'] == 900
    stored = queue.get(row['id'])
    assert stored['state']['next_offset'] is None and stored['unresolved_ids'] == ['b','c']


@pytest.mark.parametrize(('reason','pages_read','ids','status'), [
    ('request_budget',1,['1','2'],'pending'),
    ('request_budget',0,['1','2'],'paused'),
    ('request_budget',1,['1','1'],'paused'),
    ('request_budget',1,['1'],'paused'),
    ('rate_limited',1,['1','2'],'paused'),
    ('time_limit',1,['1','2'],'paused'),
])
def test_dixy_only_resumes_without_backoff_when_the_job_saved_a_contiguous_budget_slice(
        tmp_path,reason,pages_read,ids,status):
    from grocery.catalog_queue import CatalogQueue, scheduled_at

    queue = CatalogQueue(tmp_path)
    req = SearchRequest(query='творог')
    state = {'source':'dixy','query':req.query,'sales_channel':'dixy_http_store',
             'scope':'network_index_then_store_article_prices',
             'store':{'id':'100','address':'Москва, Тестовая, 1'},
             'offset':7,'next_offset':9,'total_index_hits':30,'stop_reason':reason,'product_ids':ids}
    row = queue.record(req,state,advance=True,pages_read=pages_read)
    assert row['status'] == status
    assert (scheduled_at(row,{}) == 0) == (status == 'pending')
    if status == 'pending':
        assert scheduled_at(row,{'source_paused_until':{'dixy':400}}) == 400
    else:
        assert row['last_error'] == reason


@pytest.mark.asyncio
async def test_worker_slots_serialize_independent_instances(tmp_path):
    active=0;maximum=0
    async def work():
        nonlocal active,maximum
        async with catalog_slot(tmp_path):
            active+=1;maximum=max(active,maximum);await asyncio.sleep(.01);active-=1
    await asyncio.gather(work(),work())
    assert maximum==1


def test_notification_outbox_retries_until_explicit_receipt(tmp_path):
    ledger=Ledger(tmp_path);o=offer('fresh',price=40,regular=100)
    ledger.compare([o],{'items':[]})
    pending=Ledger(tmp_path).pending()
    assert pending['event_count']==1
    ledger.compare([o],{'items':[]})
    assert ledger.pending()['event_count']==1
    ids=[d['event_id'] for d in pending['new_deals']]
    ledger.acknowledge(ids);ledger.acknowledge(ids)
    assert ledger.pending()['event_count']==0
    ledger.compare([o],{'items':[]})
    assert ledger.pending()['event_count']==0
