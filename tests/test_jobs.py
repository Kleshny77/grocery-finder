import asyncio

import httpx
import pytest

from grocery.jobs import SearchJobs
from grocery.models import Offer, SearchRequest
from grocery.progress import current_progress


@pytest.mark.asyncio
async def test_fast_search_keeps_normal_result_schema():
    async def search(request):
        return {"query": request.query, "winners": {}, "sources": []}
    jobs = SearchJobs(search)
    try:
        result=await jobs.start(SearchRequest(query="творог"))
        assert result.pop('request_budget')['used']==0
        assert result == {"query": "творог", "winners": {}, "sources": []}
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_slow_search_poll_waits_for_same_task_without_restart_or_cancellation():
    released = asyncio.Event()
    calls = 0
    async def search(request):
        nonlocal calls
        calls += 1
        await released.wait()
        return {"query": request.query, "winners": {"price": {}}, "sources": []}
    jobs = SearchJobs(search)
    try:
        pending = await jobs.start(SearchRequest(query="творог"), wait_seconds=0.001)
        assert pending["status"] == "running"
        assert pending["next_tool"] == "get_grocery_search"
        job_id = pending["job_id"]
        assert (await jobs.poll(job_id, wait_seconds=0.001))["job_id"] == job_id
        # A cancelled client/poll must not cancel its background grocery search.
        poll = asyncio.create_task(jobs.poll(job_id, wait_seconds=20))
        await asyncio.sleep(0)
        poll.cancel()
        with pytest.raises(asyncio.CancelledError):
            await poll
        assert not jobs.jobs[job_id].task.cancelled()
        released.set()
        completed = await jobs.poll(job_id, wait_seconds=0.1)
        assert completed["query"] == "творог"
        assert calls == 1
        assert await jobs.poll(job_id, wait_seconds=0) == completed
        assert calls == 1
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_failed_search_never_returns_private_exception_contents():
    async def search(request):
        raise RuntimeError("Authorization: secret-token; cookie=private")
    jobs = SearchJobs(search)
    try:
        result = await jobs.start(SearchRequest(query="творог"))
        assert result["status"] == "failed"
        assert "secret-token" not in str(result)
        assert "private" not in str(result)
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_expired_search_is_cancelled_and_removed():
    now = [100.0]
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    async def search(request):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    jobs = SearchJobs(search, ttl_seconds=900, clock=lambda: now[0])
    try:
        pending = await jobs.start(SearchRequest(query="творог"), wait_seconds=0)
        await entered.wait()
        now[0] += 901
        assert (await jobs.poll(pending["job_id"], wait_seconds=0))["status"] == "not_found"
        await asyncio.wait_for(cancelled.wait(), timeout=0.1)
        assert not jobs.jobs
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_capacity_preserves_running_work_then_evicts_completed_snapshot():
    released = asyncio.Event()
    async def search(request):
        await released.wait()
        return {"query": request.query}
    jobs = SearchJobs(search, capacity=1)
    try:
        first = await jobs.start(SearchRequest(query="творог"), wait_seconds=0)
        assert (await jobs.start(SearchRequest(query="молоко"), wait_seconds=0))["status"] == "busy"
        assert len(jobs.jobs) == 1
        released.set()
        assert (await jobs.poll(first["job_id"], wait_seconds=0.1))["query"] == "творог"
        second = await jobs.start(SearchRequest(query="молоко"), wait_seconds=0.1)
        assert second["query"] == "молоко"
        assert len(jobs.jobs) == 1
        assert (await jobs.poll(first["job_id"], wait_seconds=0))["status"] == "not_found"
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_job_http_endpoints_start_then_poll_existing_search(monkeypatch):
    from grocery import server
    released = asyncio.Event()
    calls = 0
    async def search(request):
        nonlocal calls
        calls += 1
        await released.wait()
        return {"query": request.query, "sources": [], "winners": {}}
    jobs = SearchJobs(search)
    monkeypatch.setattr(server, "jobs", jobs)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver") as client:
            pending = (await client.post("/api/search-jobs/start", params={"wait_seconds": 0}, json={"query": "творог"})).json()
            assert pending["status"] == "running"
            endpoint = "/api/search-jobs/" + pending["job_id"]
            assert (await client.get(endpoint, params={"wait_seconds": 0})).json()["job_id"] == pending["job_id"]
            released.set()
            done = await client.get(endpoint, params={"wait_seconds": 0.1})
            assert done.json()["query"] == "творог"
            assert calls == 1
            assert (await client.get(endpoint, params={"wait_seconds": 21})).status_code == 422
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_partial_offers_survive_poll_and_restart(tmp_path):
    entered = asyncio.Event()
    offer = Offer(id='1', source='magnit', name='Творог 180 г', price_rub=50)

    async def search(request):
        current_progress.get()['partial'] = {'groups': {'nearby_catalog': [offer]}}
        entered.set()
        await asyncio.Event().wait()

    storage = tmp_path / 'jobs.sqlite3'
    jobs = SearchJobs(search, storage_path=storage)
    try:
        started = await jobs.start(SearchRequest(query='творог'), wait_seconds=0)
        await entered.wait()
        job_id = started['job_id']
        assert (await jobs.poll(job_id, wait_seconds=0))['status'] == 'running'
        reopened = SearchJobs(search, storage_path=storage)
        snapshot = await reopened.poll(job_id, wait_seconds=0)
        assert snapshot['status'] == 'stopped'
        assert snapshot['partial']['groups']['nearby_catalog'][0]['price_rub'] == 50
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_recovery_does_not_confuse_reused_pid_with_original_process(tmp_path, monkeypatch):
    import os
    import sqlite3
    import time
    from grocery import jobs as jobs_module

    calls = []
    async def work(request):
        calls.append(request.query)
        return {'status':'complete','calls':len(calls)}

    storage=tmp_path/'jobs.sqlite3'
    jobs = SearchJobs(work,storage_path=storage,resume_model=SearchRequest)
    owner = os.getpid()+5000
    monkeypatch.setattr(jobs,'_owner_alive',lambda pid:True)
    monkeypatch.setattr(jobs_module,'process_started',lambda pid:'different-start' if pid==owner else 'own-start')
    resume={'request':SearchRequest(query='творог').model_dump(mode='json'),
            'deadline':time.time()+45,'restarts':0}
    jobs._store('saved','running',{'_owner_started':'old-start','_resume':resume,'requests_used':1},owner=owner)
    try:
        jobs.recover()
        done=await jobs.poll('saved',wait_seconds=2)
        assert done['calls']==1 and calls==['творог']
        jobs.recover()
        assert (await jobs.poll('saved',wait_seconds=0))['calls']==1
        jobs._store('still-owned','running',{'_owner_started':'different-start','_resume':resume},owner=owner)
        assert (await jobs.poll('still-owned',wait_seconds=0))['status']=='running'
        with sqlite3.connect(storage) as db:
            assert db.execute('SELECT owner FROM jobs WHERE id=?',('still-owned',)).fetchone()[0]==owner
    finally:
        await jobs.close()


def test_job_cleanup_is_separate_and_large_finished_results_round_trip(tmp_path, monkeypatch):
    import sqlite3
    import time
    from grocery.jobs import JOB_RETENTION_SECONDS

    path=tmp_path/'jobs.sqlite3'
    async def work(request):return {}
    jobs=SearchJobs(work,storage_path=path)
    result={'status':'complete','rows':['Магнит. Цена товара 100 рублей']*4000}
    assert jobs._store('done','finished',result)
    assert jobs._store('live','running',{'requests_used':4})
    assert jobs._store('expired','finished',{'status':'done'})
    with sqlite3.connect(path) as db:
        db.execute('UPDATE jobs SET updated=? WHERE id IN (\'expired\',\'live\')',
                   (time.time()-JOB_RETENTION_SECONDS-60,))
        db.executemany('INSERT INTO job_attempts VALUES(?,?,?)',
                       [(name,'fp',name) for name in ('done','live','expired')])
    assert jobs._store('checkpoint','running',{'requests_used':8})
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT id FROM jobs WHERE id='expired'").fetchone()
        encoding,size=db.execute("SELECT typeof(data),length(data) FROM jobs WHERE id='done'").fetchone()
        assert encoding=='blob' and size<30_000
    jobs.cleanup()
    with sqlite3.connect(path) as db:
        assert {k for k, in db.execute('SELECT key FROM job_attempts')}=={'done','live'}
        assert {k for k, in db.execute('SELECT id FROM jobs')}=={'done','live','checkpoint'}
    assert SearchJobs(work,storage_path=path)._stored('done')==result


def test_stale_poll_cannot_overwrite_concurrent_claim(tmp_path, monkeypatch):
    import sqlite3
    import time
    async def work(request):return {}
    path=tmp_path/'jobs.sqlite3'
    jobs=SearchJobs(work,storage_path=path)
    owner=63600
    jobs._store('saved','running',{'partial':{'count':1}},owner=owner)
    monkeypatch.setattr(jobs,'_owner_alive',lambda pid:False)

    def competing_claim(job_id):
        with sqlite3.connect(path) as db:
            db.execute('UPDATE jobs SET owner=?,updated=? WHERE id=?',(owner+1,time.time(),job_id))
        return False

    monkeypatch.setattr(jobs,'_try_recover',competing_claim)
    assert jobs._stored('saved')['status']=='running'
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT state,owner FROM jobs WHERE id=?',('saved',)).fetchone()==('running',owner+1)


def test_job_history_stays_bounded_across_two_simulated_weeks(tmp_path, monkeypatch):
    import sqlite3
    from grocery import jobs as jobs_module

    timestamp = [2_000_000_000.]
    monkeypatch.setattr(jobs_module.time,'time',lambda:timestamp[0])
    async def work(request):return {}
    path=tmp_path/'jobs.sqlite3'
    jobs = SearchJobs(work,storage_path=path,clock=lambda:timestamp[0])
    jobs._store('in-flight','running',{'requests_used':7})
    for day in range(14):
        jobs.cleanup()
        jobs._store(str(day),'finished',{'rows':['Снимок каталога']*5000})
        timestamp[0]+=86400
    jobs.cleanup()
    with sqlite3.connect(path) as db:
        assert {k for k, in db.execute("SELECT id FROM jobs WHERE state='finished'")}=={str(i) for i in range(7,14)}
        assert db.execute("SELECT state FROM jobs WHERE id='in-flight'").fetchone()==('running',)
        total,=db.execute("SELECT sum(length(data)) FROM jobs WHERE state='finished'").fetchone()
        assert total<64_000


def test_locked_job_database_defers_cleanup_and_keeps_last_checkpoint(tmp_path):
    import sqlite3
    from contextlib import closing

    async def work(request):return {}
    path=tmp_path/'jobs.sqlite3'
    jobs=SearchJobs(work,storage_path=path)
    assert jobs._store('saved','running',{'requests_used':3})
    with closing(sqlite3.connect(path)) as writer,writer:
        writer.execute('BEGIN IMMEDIATE')
        jobs.cleanup()
        assert jobs.next_cleanup-jobs.clock()<61
        assert not jobs._store('saved','running',{'requests_used':4})
        assert writer.execute("SELECT json_extract(data,'$.requests_used') FROM jobs WHERE id='saved'").fetchone()==(3,)
    assert jobs._store('saved','running',{'requests_used':4})
