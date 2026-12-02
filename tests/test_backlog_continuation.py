import asyncio
import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from grocery.catalog_queue import CatalogQueue, queue_by_source
from grocery.catalog_progress import CatalogProgress
from grocery.models import SearchRequest
from grocery.priority_lock import PriorityLock


def test_cursor_survives_restart_deduplicates_and_does_not_reset(tmp_path):
    q=CatalogQueue(tmp_path);req=SearchRequest(query='кола')
    first={'source':'dixy','query':'кола','store':{'id':'a'},'product_ids':['1','2'],'next_offset':2}
    q.record(req,first)
    second={**first,'product_ids':['2','3'],'seen_ids':['1','2','3'],'next_offset':4}
    q.record(req,second,advance=True,pages_read=1)
    q.record(req,first)
    resumed=CatalogQueue(tmp_path).next()
    assert resumed['state']['next_offset']==4 and resumed['unique_products_read']==3 and resumed['pages_read']==2
    q.record(req,second,advance=True,error='blocked')
    assert q.next() is None and q.rows()[0]['status']=='paused'


def test_retention_does_not_evict_unfinished_pages_or_price_checks(tmp_path):
    queue=CatalogQueue(tmp_path)
    request=SearchRequest(query='творог')
    state={'source':'dixy','query':'творог','store':{'id':'a'},'next_offset':1,'product_ids':['1']}
    pending=queue.record(request,state)
    unresolved=queue.record(request,{**state,'query':'молоко','next_offset':None,'unresolved_product_ids':['1']})
    with sqlite3.connect(queue.path) as db:
        db.executemany('INSERT INTO cursors VALUES(?,?,?)', [
            (str(i), json.dumps({'status':'complete','unresolved_ids':[]}), pending['last_attempt']+i+1)
            for i in range(501)
        ])
    queue.record(request,{**state,'query':'хлеб'})
    with sqlite3.connect(queue.path) as db:
        assert db.execute('SELECT COUNT(*) FROM cursors').fetchone()[0]==503
        assert db.execute('SELECT COUNT(*) FROM cursors WHERE id IN (?,?)',
                          (pending['id'],unresolved['id'])).fetchone()[0]==2


def test_detail_cursor_counts_only_read_products_and_keeps_channels_and_days_separate(tmp_path,monkeypatch):
    clock=[1767214790]
    monkeypatch.setattr('grocery.catalog_queue.time.time',lambda:clock[0])
    q=CatalogQueue(tmp_path)
    req=SearchRequest(query='творог')
    first={'source':'perekrestok','query':'творог','store':{'id':'p','address':'Дом 1'},
           'page':1,'next_page':1,'next_detail_offset':1,
           'product_ids':['1','2','3'],'processed_product_ids':['1']}
    q.record(req,first)
    q.record(req,{**first,'sales_channel':'published_promotions'})
    assert len(q.rows())==2 and all(r['seen_ids']==['1'] for r in q.rows())
    second={**first,'detail_offset':1,'next_page':2,'next_detail_offset':0,'processed_product_ids':['2','3']}
    q.record(req,second,advance=True)
    depth=next(r for r in CatalogProgress(tmp_path).rows() if r['channel']=='direct')
    assert depth['unique_products_read']==3 and depth['starts_at_zero'] and depth['pages']==2
    clock[0]+=86400
    row=q.current(req,first)
    assert row['state']['next_page']==2
    q.record(req,{**second,'page':2,'next_page':None,'detail_offset':0,
                  'product_ids':['4'],'processed_product_ids':['4']},advance=True)
    depth=next(r for r in CatalogProgress(tmp_path).rows() if r['channel']=='direct')
    assert depth['end_reached'] and not depth['complete']
    assert not depth['starts_at_zero'] and depth['unique_products_read']==1
    assert q.current(req,first)['seen_ids']==['4']


@pytest.mark.parametrize('legacy', [False, True])
def test_unresolved_prices_survive_midnight_restart_and_unrelated_page(tmp_path, monkeypatch, legacy):
    clock = [datetime(2026, 12, 2, 23, 59, tzinfo=ZoneInfo('Europe/Moscow')).timestamp()]
    monkeypatch.setattr('grocery.catalog_queue.time.time', lambda: clock[0])
    q = CatalogQueue(tmp_path)
    req = SearchRequest(query='творог')
    first = {'source':'dixy','query':'творог','store':{'id':'1','address':'Дом 1'},
             'offset':0,'next_offset':2,'total_index_hits':3,
             'product_ids':['1','2'],'unresolved_product_ids':['1','2']}
    row = q.record(req, first)
    if legacy:
        with sqlite3.connect(q.path) as db:
            db.execute("UPDATE cursors SET data=json_remove(data,'$.unresolved_days') WHERE id=?", (row['id'],))
    clock[0] += 120

    q = CatalogQueue(tmp_path)
    row = q.next()
    assert row['state']['next_offset'] == 2 and row['seen_ids'] == [] and row['pages_read'] == 0
    assert row['unresolved_ids'] == ['1','2'] and row['unresolved_products_from_prior_days'] == 2
    last = {**first,'offset':2,'next_offset':None,'product_ids':['3'],'unresolved_product_ids':['3']}
    q.record(req, last, advance=True)
    row, = q.rows()
    assert row['status'] == 'complete' and row['remaining_rows'] == 0 and q.next() is None
    summary, = queue_by_source([row])
    assert summary['pages_read'] == 1 and summary['unfinished_queries'] == 0
    assert summary['completed_queries_with_unresolved'] == 1
    assert summary['unresolved_products'] == 3 and summary['unresolved_products_from_prior_days'] == 2

    # A new pass confirms one of the previously unresolved prices in the same scope.
    clock[0] += 86401
    q.record(req, {**first,'unresolved_product_ids':['2']})
    row, = q.rows()
    assert row['unresolved_ids'] == ['2','3']
    assert row['unresolved_products_from_prior_days'] == 1


def test_pass_does_not_promote_overlaps_a_missing_page_or_unknown_total(tmp_path):
    p=CatalogProgress(tmp_path)
    store={'id':'p','address':'Дом 1'}
    p.record('dixy',store,'direct','творог',['1','2'],total=3,next_offset=2)
    bad=p.record('dixy',store,'direct','творог',['2','3'],offset=2,total=3,complete=True)
    assert bad['duplicate_or_invalid_ids'] and not bad['complete']
    assert p.rows()[0]['percent'] is None
    p.record('dixy',store,'direct','хлеб',['1'],total=2,next_offset=1)
    bad=p.record('dixy',store,'direct','хлеб',['2'],offset=2,total=2,complete=True)
    assert not bad['starts_at_zero'] and not bad['complete']
    tail=p.record('pyaterochka',store,'direct','творог',['1'],complete=True)
    assert tail['end_reached'] and not tail['complete']


def test_catalog_end_reports_short_native_page_across_batches(tmp_path):
    progress = CatalogProgress(tmp_path)
    store = {'id': 'shop', 'address': 'Дом 1'}
    gap = {'offset': 0, 'returned': 1, 'unreturned': 1}
    progress.record('magnit', store, 'magnit_in_store', '', ['a'],
                    total=3, next_offset=2, page_gaps=[gap])
    progress.record('magnit', store, 'magnit_in_store', '', ['c'],
                    offset=2, total=3, complete=True)
    row, = progress.rows()
    assert row['page_gaps'] == [gap]
    assert row['end_reached'] and not row['complete']
    assert row['remaining_rows'] == 1
    assert 'пропустил 1 строк' in row['remaining_description']


@pytest.mark.asyncio
async def test_selected_work_goes_ahead_of_queued_discovery_and_cancel_frees_queue():
    lock=PriorityLock();order=[]
    await lock.acquire()
    async def do(label,priority):
        async with lock.priority(priority):order.append(label)
    background=asyncio.create_task(do('discovery',10));await asyncio.sleep(0)
    selected=asyncio.create_task(do('selected',0));await asyncio.sleep(0)
    cancelled=asyncio.create_task(do('cancelled',0));await asyncio.sleep(0)
    cancelled.cancel();await asyncio.gather(cancelled,return_exceptions=True)
    await lock.release();await asyncio.gather(background,selected)
    assert order==['selected','discovery'] and not lock.waiting and not lock.busy
