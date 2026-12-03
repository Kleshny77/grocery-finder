import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from grocery.background_maintenance import catalog_tick, read_status, select_cursor
from grocery.background_worker import BackgroundCatalogWorker, CatalogAccessBlocked, CatalogFormatError
from grocery.backup import backup, restore
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import CatalogQueue
from grocery.continuation import ContinueRequest, more
from grocery.coverage_journal import CoverageJournal
from grocery.deal_watch import Ledger
from grocery.jobs import SearchJobs
from grocery.models import Offer, SearchRequest, SourceResult, Store
from grocery.offer_state import fresh_observation, observation
from grocery.price_history import PriceHistory
from grocery.wishlist import Wishlist
from grocery.worker_limit import catalog_slot


def test_replay_survives_failure_on_either_side_of_projection(tmp_path, monkeypatch):
    queue = CatalogQueue(tmp_path)
    request = SearchRequest(query='кола')
    store = Store(id='s', name='Дикси', address='Улица 1', latitude=55.81, longitude=37.76)
    offer = Offer(id='sku', source='dixy', name='Кола', price_rub=60, store=store,
                  store_context_verified=True, fulfillment='pickup')
    result = SourceResult(source='dixy', status='ok', stores=[store], offers=[offer])
    cursor = {'source':'dixy','query':'кола','store':store.model_dump(),'product_ids':['sku'],
              'next_offset':1,'read_at':time.time()}
    real_record = CatalogProgress.record
    with monkeypatch.context() as faults:
        def interrupted(*args, **kwargs):
            raise sqlite3.OperationalError('injected projection error')
        faults.setattr(CatalogProgress, 'record', interrupted)
        queue.record(request, cursor, offers=result.offers, observation=(request, result))
    assert queue.rows()[0]['state']['next_offset'] == 1
    batch, = queue.batches(pending='depth')
    assert batch['offers'][0]['observed_at'] == offer.observed_at
    with monkeypatch.context() as faults:
        faults.setattr(queue, 'acknowledge_batch', interrupted)
        with pytest.raises(sqlite3.OperationalError):
            queue.project_depth()
    assert CatalogProgress.record is real_record
    reopened = CatalogQueue(tmp_path)
    reopened.project_depth()
    reopened.project_observations()
    assert not reopened.batches(pending='depth')
    assert CatalogProgress(tmp_path).rows()[0]['pages'] == 1
    price = CoverageJournal(tmp_path).data['branches']['dixy:s']['last_price_example']
    assert price['observed_at'] == offer.observed_at
    with sqlite3.connect(PriceHistory(tmp_path).path) as db:
        assert db.execute('SELECT price FROM prices').fetchall() == [(60,)]


@pytest.mark.asyncio
async def test_attempt_key_survives_restart_and_rejects_different_payload(tmp_path):
    reads = []
    async def work(request):
        reads.append(request.query)
        return {'status':'complete'}

    path = tmp_path / 'jobs.sqlite3'
    jobs = SearchJobs(work, storage_path=path)
    key = 'attempt-id-persisted'
    req = SearchRequest(query='творог')
    first = await jobs.start(req, attempt_key=key)
    await jobs.close()
    resumed = SearchJobs(work, storage_path=path)
    try:
        assert (await resumed.start(req, attempt_key=key))['job_id'] == first['job_id']
        with pytest.raises(ValueError, match='другому запросу'):
            await resumed.start(SearchRequest(query='молоко'), attempt_key=key)
        assert reads == ['творог']
    finally:
        await resumed.close()


def cursor(source, key):
    return {'source':source,'id':key,'status':'pending','last_attempt':1,'state':{'store':{'id':key}}}


def test_lost_start_reuses_key_and_branch_failure_does_not_pause_network(tmp_path):
    request = SearchRequest(query='творог')
    store = Store(id='one', name='Дикси', address='Тестовая, 1', latitude=55.81, longitude=37.76)
    queued = CatalogQueue(tmp_path).record(request, {
        'source':'dixy','query':request.query,'store':store.model_dump(),'sales_channel':'dixy_http_store',
        'fulfillment':'pickup','offset':0,'next_offset':1,'product_ids':['100'],'total_index_hits':2,
    })
    attempts = []
    def handle(request):
        if request.method == 'POST':
            attempts.append((request.headers['Idempotency-Key'], json.loads(request.content)))
            if len(attempts) == 1:
                raise httpx.ReadTimeout('simulated lost response', request=request)
            return httpx.Response(200, json={'job_id':'saved','status':'running'})
        assert request.url.path.endswith('/jobs/saved')
        return httpx.Response(200, json={'status':'rate_limited','failure_scope':'branch'})

    with httpx.Client(base_url='http://local', transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ReadTimeout):
            catalog_tick(tmp_path, client, {}, None)
        catalog_tick(tmp_path, client, read_status(tmp_path), None)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    saved = read_status(tmp_path)
    assert saved['source_paused_until'] == {}
    assert saved['cursor_paused_until'][queued['id']] > time.time()
    assert saved['branch_paused_until']['dixy:one'] > time.time()
    assert saved['recent_batches'][-1]['reason'] == 'rate_limited'


def test_rare_source_gets_an_eligible_turn():
    rows = [cursor('perekrestok','often'), cursor('dixy','rare')]
    clock = time.time()
    assert select_cursor(rows, {}, {}, now=clock,
                         source_last_attempts={'perekrestok':clock})['id'] == 'rare'


def test_interrupted_moscow_day_reuses_completed_stage(tmp_path, monkeypatch):
    monkeypatch.setattr('grocery.deal_watch.now', lambda: '2026-12-02T10:28:00+03:00')
    ledger = Ledger(tmp_path)
    run_id = ledger.start_run(scheduled=True)
    assert ledger.step(run_id, 'wishlist', lambda: {'checked':19}) == {'checked':19}
    ledger.finish_run(run_id, 'error', {'scope':'daily'})
    ledger = Ledger(tmp_path)
    assert ledger.start_run(scheduled=True) == run_id
    assert ledger.step(run_id, 'wishlist', lambda: pytest.fail('duplicated check')) == {'checked':19}
    ledger.finish_run(run_id, 'complete', {'scope':'daily'}, advance_cursor=True)
    ledger.finish_run(run_id, 'complete', {'scope':'daily'}, advance_cursor=True)
    assert ledger.cursor() == 1


def test_prepare_chat_keeps_event_unread_across_restart(tmp_path):
    ledger = Ledger(tmp_path)
    saved = ledger.delivery_test(attempt='fixture', code='0000')
    event_id = saved['event_id']
    ledger.prepare_chat('chat:fixture', [event_id])
    ledger.prepare_chat('chat:fixture', [event_id])
    ledger = Ledger(tmp_path)
    event, = ledger.pending()['delivery_checks']
    assert event['event_id'] == event_id and event['delivery_state'] == 'queued'
    assert event['chat_prepared_at']
    with sqlite3.connect(ledger.path) as db:
        assert db.execute('SELECT count(*) FROM chat_attempts').fetchone()[0] == 1
    ledger.acknowledge([event_id])
    assert not ledger.pending()['delivery_checks']


@pytest.mark.asyncio
@pytest.mark.parametrize(('status','data','kind'), [(403,None,'http_forbidden'),(429,None,'rate_limited'),
    (200,None,'schema_changed'),(200,{'items':[]},'empty')])
async def test_worker_separates_retailer_refusal_and_empty_response(tmp_path,status,data,kind,monkeypatch):
    worker = BackgroundCatalogWorker(SimpleNamespace(runtime=tmp_path))
    async def drain():
        return None
    async def receive(_timeout):
        return {'status':status,'data':data}
    monkeypatch.setattr(worker, 'receive', receive)
    worker.process = SimpleNamespace(stdin=SimpleNamespace(write=lambda _data:None, drain=drain))
    if kind == 'empty':
        assert await worker.read({'action':'catalog'}) == {'items':[]}
    elif kind == 'schema_changed':
        with pytest.raises(CatalogFormatError):
            await worker.read({'action':'catalog'})
    else:
        with pytest.raises(CatalogAccessBlocked) as error:
            await worker.read({'action':'catalog'})
        assert error.value.code == kind


@pytest.mark.asyncio
@pytest.mark.parametrize('same_address',[True,False])
async def test_ozon_restarts_page_boundary_only_for_verified_address(tmp_path, monkeypatch, same_address):
    request = SearchRequest(query='кола')
    state = {'source':'ozon_fresh','query':'кола','selected_address':request.location.address,
             'page':1,'next_page':1,'next_detail_offset':1,'processed_product_ids':['old']}
    queue = CatalogQueue(tmp_path)
    queue.record(request,state)
    result = SourceResult(source='ozon_fresh', status='partial', error_code='page_changed',
        browser_evidence={'pagination_restart_address':request.location.address if same_address else 'Москва, Тверская, 1'})
    start = SourceResult(source='ozon_fresh', status='partial', browser_evidence={'pagination':[state]})
    async def read(_request):
        return result
    monkeypatch.setattr('grocery.continuation.BackgroundOzon', lambda _transport:SimpleNamespace(search=read))
    snapshot = SimpleNamespace(request=request, results=[start])
    engine = SimpleNamespace(_get_snapshot=lambda _key:snapshot, search_lock=asyncio.Lock(),
                             transport=None, catalog_queue=queue)
    reply = await more(engine,'saved',ContinueRequest(source='ozon_fresh'))
    assert reply['status'] == ('index_restarted' if same_address else 'page_changed')
    assert queue.rows()[0]['state']['next_detail_offset'] == (0 if same_address else 1)


@pytest.mark.asyncio
async def test_cancelled_worker_releases_its_slot(tmp_path):
    entered = asyncio.Event()
    async def incumbent():
        async with catalog_slot(tmp_path):
            entered.set()
            await asyncio.Event().wait()
    job = asyncio.create_task(incumbent())
    await entered.wait()
    job.cancel()
    await asyncio.gather(job, return_exceptions=True)
    async with catalog_slot(tmp_path):
        assert job.cancelled()


def test_stale_future_or_missing_card_is_not_fresh_absence():
    now = datetime.now(timezone.utc)
    assert not fresh_observation((now + timedelta(seconds=1)).isoformat(), as_of=now)
    assert not fresh_observation(now.isoformat(), as_of=now, cached=True)
    assert observation({'observed_at':now.isoformat(),'availability':'unavailable'},
                       'product_page_missing',as_of=now)['state'] == 'unread'


def test_backup_restores_unread_id_and_refuses_a_corrupt_copy(tmp_path):
    live = tmp_path / 'live'
    live.mkdir()
    CatalogQueue(live)
    Wishlist(live)
    PriceHistory(live)
    event = Ledger(live).delivery_test(attempt='restore', code='0000')
    (live / 'secret-profile.json').write_text('never copy')
    bundle = tmp_path / 'bundle'
    restored = tmp_path / 'restored'
    assert backup(live, bundle) == restore(bundle, restored)
    assert not (bundle / 'secret-profile.json').exists()
    assert Ledger(restored).pending()['delivery_checks'][0]['event_id'] == event['event_id']
    with (bundle / 'deal-watch.sqlite3').open('ab') as stream:
        stream.write(b'corrupt')
    with pytest.raises(ValueError, match='Контрольная сумма'):
        restore(bundle, tmp_path / 'broken')
    assert not (tmp_path / 'broken').exists()
