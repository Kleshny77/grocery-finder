"""Verify already published photos without another catalog or price read."""
import asyncio
from collections import Counter
import sqlite3
import time

import httpx

from .budget import Budget, BudgetExceeded, current_budget
from .catalog_progress import CatalogProgress, card_observed_time, winelab_card_fields
from .catalog_queue import CURSOR_FAILURE_COOLDOWN, cursor_channel, cursor_in_sales_scope
from .deep_catalog import branch_matches
from .market import canonical_text
from .product_media import (PHOTO_RECHECK_SECONDS, WINELAB_PHOTO_PAUSE, image_retry_after,
                            verified_photo, verify_photo, winelab_image_sku)
from .progress import current_job_id
from .winelab import exact_title
from .worker_limit import catalog_slot


SOURCE = 'winelab'
SCOPE = 'search_results'
PHOTO_LIMIT = 4


def photo_cursor(row):
    cursor = row['state']
    return (row['source']==cursor.get('source')==SOURCE and cursor_channel(cursor)=='direct'
            and cursor.get('scope')==SCOPE and cursor.get('winelab_locator_only') is False
            and row['status'] in {'pending','complete','paused'} and cursor_in_sales_scope(row))


def photo_target(progress, row):
    if not photo_cursor(row):
        return None
    cursor = row['state']
    target = progress.saved_pass(SOURCE,cursor['store']['id'],'direct',cursor['query'])
    if (target is not None and target['scope']==SCOPE and target['day']==row['read_day']
            and target['last_observed_at']==cursor.get('read_at') and target['next_offset']==cursor.get('next_offset')
            and target['ids']==row['seen_ids'] and branch_matches(target['store'],cursor['store'])):
        return target
    return None


def photo_candidates(target, clock):
    cards = target.get('sku_card_observations',{})
    titles = Counter(canonical_text(card['name']) for card in cards.values() if card.get('name'))
    ready, delayed = {}, []
    for sku in target['ids']:
        card = cards.get(sku) or {}
        observed = card_observed_time(card.get('observed_at'))
        name, url = card.get('name'), card.get('photo_candidate')
        if (observed is None or not 0 <= clock-observed <= PHOTO_RECHECK_SECONDS
                or card.get('retailer_article')!=sku or card.get('store_id')!=target['store']['id']
                or card.get('store_address')!=target['store']['address'] or card.get('exact_variant') is not True
                or not exact_title(name) or titles[canonical_text(name)]!=1 or winelab_image_sku(url)!=sku):
            continue
        if (photo := verified_photo(SOURCE,card.get('photo'))) and photo['url']==url:
            checked = card_observed_time(photo['checked_at'])
            if checked is not None and 0 <= clock-checked <= PHOTO_RECHECK_SECONDS:
                continue
        retry = (card.get('photo_attempt') or {}).get('retry_after',0)
        if retry > clock:
            delayed.append(retry)
        else:
            ready[sku] = card
    return ready, len(ready)+len(delayed), min(delayed,default=0)


def photo_plan(progress, row, *, now):
    try:
        if target := photo_target(progress,row):
            ready,pending,retry_after = photo_candidates(target,now)
            return {'ready':len(ready),'pending':pending,'retry_after':retry_after if not ready else 0}
    except (OSError,sqlite3.Error):
        pass
    return None


async def audit_photos(engine, queue_id, limit, seconds, *, expected_last_attempt, idle_only):
    if idle_only and (engine.search_lock.busy or engine.search_lock.has_waiters):
        return {'status':'busy'}
    transport = engine.transport
    async with engine.search_lock, catalog_slot(transport.runtime,transport.background_catalog_lock):
        try:
            return await audit_locked(engine,queue_id,limit,seconds,expected_last_attempt)
        except (OSError,sqlite3.Error):
            return {'status':'winelab_photo_store_unavailable'}


async def audit_locked(engine, queue_id, limit, seconds, expected_last_attempt):
    queue = engine.catalog_queue
    progress = CatalogProgress(engine.transport.runtime)
    job = current_job_id.get()
    if receipt := progress.branch_field_audit_receipt(job):
        return receipt
    try:
        row = queue.get(queue_id)
    except ValueError:
        return {'status':'cursor_expired'}
    if row['last_attempt'] != expected_last_attempt:
        return {'status':'cursor_already_advanced'}
    target = photo_target(progress,row)
    if target is None:
        return {'status':'winelab_photo_pass_required'}
    clock = time.time()
    if (paused := queue.source_retry_after(WINELAB_PHOTO_PAUSE)) > clock:
        return {'status':'backoff','retry_after':paused,'failure_scope':'photo'}
    if (paused := max(queue.source_retry_after(SOURCE),row.get('retry_after',0))) > clock:
        return {'status':'backoff','retry_after':paused}
    ready,pending,retry = photo_candidates(target,clock)
    result = {'status':'photos_audited','source':SOURCE,'store_id':target['store']['id'],'query':target['query'],
              'field_audit':{'pending_before_read':pending,'attempted':0,'photos_written':0}}
    if not ready:
        return result | ({'status':'backoff','retry_after':retry} if pending else
                         {'field_coverage':winelab_card_fields(target)})

    selected = dict(list(ready.items())[:limit])
    budget = Budget(len(selected),parent=current_budget.get())
    marker = current_budget.set(budget)
    outcomes = {}
    try:
        async with asyncio.timeout(min(seconds,12)):
            for sku,card in selected.items():
                photo = await verify_photo(engine.transport.http,SOURCE,card['photo_candidate'])
                delay = CURSOR_FAILURE_COOLDOWN if photo['state']=='unverified' else PHOTO_RECHECK_SECONDS
                outcomes[sku] = photo | {'retry_after':time.time()+delay}
    except httpx.HTTPStatusError as error:
        retry = image_retry_after(error,cooldown=CURSOR_FAILURE_COOLDOWN)
        queue.pause_source(WINELAB_PHOTO_PAUSE,retry)
        result.update(status='backoff',failure_scope='photo',retry_after=retry,http_status=error.response.status_code)
    except (TimeoutError,httpx.TimeoutException):
        result.update(status='backoff',retry_after=time.time()+CURSOR_FAILURE_COOLDOWN)
    except BudgetExceeded:
        result['status'] = 'request_budget'
    finally:
        current_budget.reset(marker)
    request_budget = {'used':budget.used,'limit':budget.limit}
    result['request_budget'] = request_budget
    if not outcomes:
        return result
    saved = queue.save_current_field_audit(row,
        lambda: progress.save_branch_card_fields(target,selected,outcomes,result,job,mode='verify_photo'),photo_cursor)
    return saved or {'status':'catalog_generation_changed','request_budget':request_budget}
