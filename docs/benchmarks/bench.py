"""Compare local grocery paths on independent copies of one SQLite snapshot."""
import argparse
import asyncio
import json
from pathlib import Path
import resource
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time


def timing(samples):
    ordered = sorted(samples)
    p95 = ordered[max(0, (len(ordered) * 95 + 99) // 100 - 1)]
    return {'samples': len(samples), 'median_ms': round(statistics.median(ordered), 2), 'p95_ms': round(p95, 2)}


async def worker(variant, only_health):
    import httpx
    from grocery import server
    engine = server.engine
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://testserver') as client:
        if only_health:
            assert (await client.get('/health')).raise_for_status().json()['ok']
            return {}
        routes = {'health': '/health', 'progress': '/api/catalog-progress', 'queue_full': '/api/catalog-queue',
                  'queue_for_daily': '/api/catalog-queue' + ('?summary_only=true' if variant == 'after' else ''),
                  'wishlist_full': '/api/wishlist', 'wishlist_for_discovery': '/api/wishlist' +
                    ('?monitor=true&include_items=false' if variant == 'after' else '')}
        results = {}
        for name, path in routes.items():
            await client.get(path)
            elapsed = []
            for _ in range(20):
                started = time.perf_counter()
                r = (await client.get(path)).raise_for_status()
                elapsed.append((time.perf_counter() - started) * 1000)
            results[name] = {**timing(elapsed), 'response_bytes': len(r.content)}
            if name == 'wishlist_full':
                original_wishlist = r.json()
        rows = engine.catalog_queue.rows()
        keys = [row['id'] for row in rows][:40]
        lookup = []
        for key in keys:
            started = time.perf_counter()
            assert engine.catalog_queue.get(key)['id'] == key
            lookup.append((time.perf_counter() - started) * 1000)
        results['cursor_lookup'] = timing(lookup)

        from grocery.continuation import ContinueRequest, DixyNative, more
        from grocery.models import SearchRequest, SourceResult, Store
        activate = None
        async def open_worker(self, operation, *, ready_timeout):
            return await operation()
        async def page(self, _request):
            state = self.continuation_state
            offset = state['next_offset']
            if offset == 0:
                activate.set()
            await asyncio.sleep(.035)
            return SourceResult(source='dixy',status='partial',stores=[branch],browser_evidence={
                'pagination':[{**state,'offset':offset,'next_offset':offset+1 if offset<2 else None,
                               'product_ids':[str(offset+1)],'pages_read':1}]})
        DixyNative.with_worker, DixyNative.read_catalog = open_worker, page
        waited = []
        for i in range(12):
            activate = asyncio.Event()
            req=SearchRequest(query=f'Замер очереди {i}')
            branch=Store(id='benchmark',name='Дикси',address='Москва, Тестовая, 1',latitude=55.8084,longitude=37.7601)
            state={'source':'dixy','store':branch.model_dump(),'sales_channel':'dixy_web_store','query':req.query,
                   'offset':0,'next_offset':0,'limit':10,'total_index_hits':3,'product_ids':[],'pages_read':0}
            sid=engine._save_snapshot(req,[SourceResult(source='dixy',status='partial',browser_evidence={'pagination':[state]})])
            options={'yield_at_page_boundary':True} if variant=='after' else {}
            background=asyncio.create_task(more(engine,sid,ContinueRequest(source='dixy',store_id=branch.id,max_pages=3,**options)))
            await asyncio.wait_for(activate.wait(),2)
            started=time.perf_counter()
            async with engine.search_lock.priority(0):
                waited.append((time.perf_counter()-started)*1000)
                expected=1 if variant=='after' else None
                assert engine.catalog_queue.current(req,state)['state']['next_offset']==expected
            await background
        results['foreground_wait_fixture'] = timing(waited)

        from grocery import wishlist
        from grocery.models import now
        selected = server.app.state.wishlist.selected()
        same = next(row for row in selected if row['original']['source'] in wishlist.REFRESH_SOURCES)
        native_calls = []
        async def fixture(_engine, offers, _request, **_):
            native_calls.append(len(offers))
            started = time.perf_counter()
            await asyncio.sleep(.035)
            fixture_elapsed.append((time.perf_counter() - started)*1000)
            return {'items': [{'status':'refreshed','checked_at':now(), 'current':o.model_copy(update={'observed_at':now()}).model_dump()}
                              for o in offers]}
        wishlist.refresh = fixture
        elapsed, fixture_elapsed = [], []
        for _ in range(12):
            started = time.perf_counter()
            options = {'compact':True} if variant == 'after' else {}
            result = await server.app.state.wishlist.check(engine,preserve_choices=True,keys={same['key']},**options)
            assert result['check_summary']['read'] == 1
            elapsed.append((time.perf_counter()-started)*1000)
        assert native_calls == [1]*12
        results['exact_wish_fixture'] = {**timing(elapsed), 'fixture_network': timing(fixture_elapsed),
                                        'result_bytes':len(json.dumps(result,ensure_ascii=False).encode())}

        from grocery.jobs import SearchJobs
        db_path = engine.transport.runtime/'search-jobs.sqlite3'
        jobs = SearchJobs(engine.search, storage_path=db_path)
        real_connect = sqlite3.connect
        statements = []
        def connect(*args, **kwargs):
            db = real_connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: statements.append(sql.split(maxsplit=1)[0].upper()))
            return db
        sqlite3.connect = connect
        elapsed = []
        try:
            for i in range(40):
                started = time.perf_counter()
                assert jobs._store('benchmark-running', 'running', {'requests_used':i})
                elapsed.append((time.perf_counter()-started)*1000)
        finally:
            sqlite3.connect = real_connect
        results['checkpoint'] = {**timing(elapsed), 'insert':statements.count('INSERT'), 'delete':statements.count('DELETE')}
        assert jobs._store('benchmark-compression','finished',original_wishlist)
        with sqlite3.connect(db_path) as db:
            results['finished_payload_bytes'], = db.execute("SELECT length(CAST(data AS BLOB)) FROM jobs WHERE id='benchmark-compression'").fetchone()
        results['peak_memory_mib'] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024*1024),1)
    return results


def run(root, source):
    variants = {'before':root/'before','after':root/'after'}
    if variants['after'].exists():
        shutil.rmtree(variants['after'] / 'grocery',ignore_errors=True)
    shutil.copytree(source/'grocery',variants['after']/'grocery',ignore=shutil.ignore_patterns('__pycache__'))
    results = {}
    for variant, target in variants.items():
        state = target/'.runtime'
        shutil.rmtree(state,ignore_errors=True)
        shutil.copytree(root/'snapshot',state)
        clock = []
        command = [sys.executable,'-B',str(Path(__file__).resolve()),'--worker',variant]
        for _ in range(7):
            started = time.perf_counter()
            subprocess.run(command+['--health'],cwd=target,check=True,capture_output=True,text=True)
            clock.append((time.perf_counter()-started)*1000)
        response = subprocess.run(command,cwd=target,capture_output=True,text=True)
        if response.returncode:
            raise RuntimeError(response.stderr)
        results[variant] = {'cold_import_and_health':timing(clock), **json.loads(response.stdout)}
    return results


if __name__ == '__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--worker',choices=['before','after'])
    p.add_argument('--health',action='store_true')
    p.add_argument('--source',type=Path)
    a=p.parse_args()
    if a.worker:
        sys.path.insert(0,str(Path.cwd()))
        print(json.dumps(asyncio.run(worker(a.worker,a.health))))
    else:
        result=run(Path(__file__).resolve().parent,a.source.resolve())
        print(json.dumps(result,indent=2))
