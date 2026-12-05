"""Read a bounded batch of exact category cursors in one pickup session."""

import asyncio
import time

from .budget import current_budget
from .catalog_queue import (catalog_cooldown, cursor_channel, magnolia_cursor_scope,
                            magnolia_refresh_due, scheduled_at)
from .continuation import ContinueRequest, more, same_branch
from .magnolia import Magnolia
from .models import SearchRequest, SourceResult, Store
from .progress import current_progress, save_progress
from .ranking import normalized_address


CONTINUE_BATCH = {
    'category_page_read', 'index_restarted', 'cursor_already_advanced',
    'cursor_expired', 'no_next_page', 'cursor_on_pause', 'category_context_changed',
}


def _queued_row(queue, entry):
    try:
        return queue.get(entry.queue_id)
    except ValueError:
        return None


def _same_scope(rows):
    stores = []
    paths = set()
    for row in rows:
        state = row['state']
        category = magnolia_cursor_scope(state)
        if not category or cursor_channel(state)!='direct' or category[1] in paths:
            return False
        candidate = Store.model_validate(state['store'])
        if (not normalized_address(candidate.address) or candidate.latitude is None or not abs(candidate.latitude)<=90
                or candidate.longitude is None or not abs(candidate.longitude)<=180):
            return False
        if any(not same_branch(store,candidate) for store in stores):
            return False
        stores.append(candidate)
        paths.add(category[1])
    return True


async def read_category_batch(engine, entries, budget_seconds):
    from .background_maintenance import read_status

    queue = engine.catalog_queue
    ready = [row for entry in entries if (row := _queued_row(queue,entry)) is not None]
    if not _same_scope(ready):
        return {'status':'magnolia_batch_scope_mismatch','pages_read':0,'category_results':[],
                'full_assortment_verified':False}

    progress = current_progress.get()
    checkpoint = (progress.setdefault('magnolia_batch_progress',{'results':[]})
                  if progress is not None else {'results':[]})
    results = checkpoint['results']
    done = {result['queue_id'] for result in results}
    loop = asyncio.get_running_loop()
    deadline = loop.time()+budget_seconds
    async with Magnolia(engine.transport).client() as client:
        reader = Magnolia(engine.transport,continuation_client=client)
        for entry in entries:
            if entry.queue_id in done:
                continue
            if 'stop' in checkpoint:
                break
            clock = time.time()
            remaining = deadline-loop.time()
            row = _queued_row(queue,entry)
            if row is None:
                result = {'status':'cursor_expired'}
            elif row['last_attempt']!=entry.expected_last_attempt:
                result = {'status':'cursor_already_advanced'}
            elif (pause := max(catalog_cooldown(row,read_status(engine.transport.runtime)),row.get('retry_after',0)))>clock:
                result = {'status':'cursor_on_pause','retry_after':pause}
            elif (due := scheduled_at(row,{})) is None or due>clock:
                result = {'status':'no_next_page'}
            elif remaining<=0:
                result = {'status':'time_limit'}
            elif (budget := current_budget.get()) is not None and budget.remaining()==0:
                result = {'status':'request_budget'}
            else:
                state = row['state']
                request = SearchRequest.model_validate(row['request'])
                snapshot_id = engine._save_snapshot(request,[SourceResult(
                    source='magnolia',status='partial',browser_evidence={'pagination':[state]})])
                more_request = ContinueRequest(source='magnolia',store_id=state['store']['id'],
                    query=state['query'],max_pages=1,budget_seconds=max(10,int(remaining)),yield_at_page_boundary=True)
                try:
                    result = await asyncio.wait_for(more(engine,snapshot_id,more_request,
                        expected_last_attempt=row['last_attempt'],magnolia_reader=reader,
                        refresh_magnolia=magnolia_refresh_due(row) is not None),remaining)
                except asyncio.TimeoutError:
                    result = {'status':'time_limit'}
            result = {key:result[key] for key in ('status','pages_read','next_position',
                                                'failure_scope','read_failure','retry_after') if key in result}
            result['queue_id'] = entry.queue_id
            result.setdefault('pages_read',0)
            if retry_after := (result.get('read_failure') or {}).get('retry_after'):
                result['retry_after'] = max(result.get('retry_after',0),retry_after)
            results.append(result)
            if result['status'] not in CONTINUE_BATCH:
                checkpoint['stop'] = result
            if save := save_progress.get():
                save()

    response = {'status':'magnolia_batch_complete','category_results':results,'full_assortment_verified':False,
                'pages_read':sum(result['pages_read'] for result in results)}
    if stop := checkpoint.get('stop'):
        response.update({key:stop[key] for key in ('status','failure_scope','read_failure','retry_after') if key in stop},
                        stop_queue_id=stop['queue_id'])
    return response
