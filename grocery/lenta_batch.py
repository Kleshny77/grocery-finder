"""Read unopened sections under one verified Lenta pickup context."""

import asyncio
import time

import httpx

from .budget import BudgetExceeded
from .catalog_queue import catalog_cooldown
from .deep_catalog import branch_matches
from .lenta import Lenta, PICKUP_CHANNEL
from .lenta_catalog import (UNREADABLE_CATEGORY_STOPS, category_error, category_id, read_window,
                            record_access_failure, store_context, unopened_section)
from .models import SearchRequest
from .preferences import sales_scope_allowed
from .progress import current_progress, save_progress


def get_row(queue, entry):
    try:
        return queue.get(entry.queue_id)
    except ValueError:
        return None


async def read_category_batch(engine, entries, budget_seconds):
    from .background_maintenance import read_status

    queue = engine.catalog_queue
    progress = current_progress.get()
    checkpoint = progress.setdefault('lenta_batch_progress',{}) if progress is not None else {}
    results = checkpoint.setdefault('results',[])
    finished = {row['queue_id'] for row in results}
    if not sales_scope_allowed('lenta',PICKUP_CHANNEL):
        return {'status':'excluded_channel','pages_read':0}

    async def read_sections():
        rows = [get_row(queue,entry) for entry in entries]
        stores = [row['state']['store'] for row in rows if row and row['source']=='lenta'
                  and row['state'].get('sales_channel')==PICKUP_CHANNEL and category_id(row['state']) is not None]
        if (len(stores)!=sum(row is not None for row in rows)
                or stores and any(not branch_matches(stores[0],store) for store in stores)):
            return {'status':'lenta_batch_scope_mismatch'}
        if (pause := queue.source_retry_after('lenta'))>time.time():
            return {'status':'backoff','retry_after':pause}
        state = read_status(engine.transport.runtime)
        reader = Lenta(engine.transport)
        context = None
        for entry,row in zip(entries,rows,strict=True):
            if entry.queue_id in finished:
                continue
            if row is None:
                status = 'cursor_expired'
            elif row['last_attempt']!=entry.expected_last_attempt:
                queue.project_depth()
                status = 'cursor_already_advanced'
            elif not unopened_section(row):
                status = 'no_next_page'
            elif max(row.get('retry_after',0),catalog_cooldown(row,state))>time.time():
                status = 'cursor_on_pause'
            else:
                request = SearchRequest.model_validate(row['request'])
                if context is None:
                    context = await store_context(reader,request,row['state']['store']['id'])
                store, _, menu, digest, _ = context
                if not branch_matches(store.model_dump(),row['state']['store']):
                    return {'status':'context_unverified','failure_scope':'branch','stop_queue_id':entry.queue_id}
                try:
                    evidence = await read_window(reader,store,row['state'],menu,digest)
                    status = evidence.error_code
                except ValueError as error:
                    status = category_error(error)
                if status:
                    queue.record(request,row['state'],advance=True,pages_read=0,error=status)
                    if status not in UNREADABLE_CATEGORY_STOPS:
                        return {'status':status,'stop_queue_id':entry.queue_id}
                else:
                    cursor, = evidence.browser_evidence['pagination']
                    queue.record(request,cursor,advance=True,offers=evidence.offers,observation=(request,evidence))
                    result = {'status':'category_page_read','pages_read':1,'next_position':cursor['next_offset']}
            if status:
                result = {'status':status,'pages_read':0}
            results.append(result | {'queue_id':entry.queue_id})
            if save := save_progress.get():
                save()
        return {'status':'lenta_batch_complete'}

    async with engine.search_lock:
        try:
            async with asyncio.timeout(budget_seconds):
                final = await read_sections()
        except BudgetExceeded:
            final = {'status':'request_budget'}
        except TimeoutError:
            final = {'status':'time_limit'}
        except httpx.HTTPStatusError as error:
            refusal = record_access_failure(queue,error)
            final = {'status':refusal['error_code'],'read_failure':refusal}
            if 'retry_after' in refusal:
                final.update(retry_after=refusal['retry_after'],failure_scope='source')
        except ValueError as error:
            final = {'status':category_error(error)}
        except httpx.HTTPError:
            final = {'status':'lenta_catalog_unavailable'}
    return final | {'category_results':results,'pages_read':sum(row['pages_read'] for row in results),
                    'full_assortment_verified':False}
