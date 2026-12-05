"""Audit independent fields tied to exact saved Amwine cards."""
import asyncio
from collections import Counter
from email.utils import parsedate_to_datetime
import json
import math
import sqlite3
import time

import httpx

from .amwine import (ACCESS_STOPS, BASE, CATEGORY_SCOPE, SCOPE, AmwineReadError, card_path, failure_code,
                     native_photo_candidate, native_product_name, product_from_html, require_selected,
                     select_branch)
from .budget import Budget, BudgetClient, BudgetExceeded, current_budget
from .catalog_progress import CatalogProgress, amwine_card_fields, amwine_nutrition_record, card_observed_time
from .catalog_queue import CURSOR_FAILURE_COOLDOWN, cursor_channel
from .deep_catalog import branch_matches
from .models import Store, now
from .normalize import assorted_product
from .preferences import sales_scope_allowed
from .product_media import image_url, verified_photo, verify_photo
from .progress import current_job_id
from .worker_limit import catalog_slot


ANCHOR_MAX_AGE = 24 * 3600
FIELD_RECHECK_SECONDS = 24 * 3600
FIELD_LIMIT = 4
FIELD_RESULT = {'verify_photo':'photos_audited','recover_photo':'photo_candidates_read',
                'nutrition':'nutrition_audited'}


def photo_cursor(row):
    state = row['state']
    return (row['source'] == 'amwine' and state.get('source') == 'amwine'
            and cursor_channel(state) == 'direct' and row['status'] in {'pending','complete','paused'}
            and state.get('scope') in {CATEGORY_SCOPE,SCOPE})


def photo_target(progress, row):
    if not photo_cursor(row):
        return None
    state = row['state']
    store = state['store']
    internal_id = state.get('am_internal_id')
    if not internal_id or not isinstance(state.get('am_candidates'), list):
        return None
    category = state.get('am_category')
    context = json.dumps([internal_id, category, CATEGORY_SCOPE]) if category else internal_id
    target = progress.saved_pass('amwine',store['id'],'direct',state['query'],context)
    if (target is None or target['scope'] != state['scope']
            or target['day'] != row['read_day'] or target.get('last_observed_at') != state.get('read_at')
            or target.get('next_offset') != state.get('next_offset') or target['ids'] != row['seen_ids']
            or not branch_matches(target['store'],store)):
        return None
    return target


def field_candidates(target, state, clock, *, mode):
    cards = target.get('sku_card_observations', {})
    urls = Counter(card['photo_candidate'] for card in cards.values() if card.get('photo_candidate'))
    expected = {item['article']:item for item in state['am_candidates']}
    ready, delays = {}, []
    for sku in target['ids']:
        card, anchor = cards.get(sku), expected.get(sku)
        if card is None or anchor is None:
            continue
        observed = card_observed_time(card.get('observed_at'))
        name = card.get('name')
        if (observed is None or not 0 <= clock-observed <= ANCHOR_MAX_AGE
                or not isinstance(name,str) or not name.strip() or assorted_product(name)
                or card.get('retailer_article') != sku or str(card.get('native_product_id')) != str(anchor['id'])
                or card.get('store_id') != target['store']['id']
                or card.get('am_internal_id') != state['am_internal_id']
                or card.get('url') != BASE+anchor['path']):
            continue
        if mode == 'nutrition':
            if card_path(card['url']) != anchor['path'] or card_observed_time(card.get('nutrition_observed_at')) is not None:
                continue
            attempt = card.get('nutrition_attempt')
        elif mode == 'recover_photo':
            if card.get('photo_candidate') or card_path(card['url']) != anchor['path']:
                continue
            attempt = card.get('photo_candidate_attempt')
        else:
            url = image_url('amwine',card.get('photo_candidate'))
            if not url or urls[url] != 1:
                continue
            if (photo := verified_photo('amwine',card.get('photo'))) and photo['url'] == url:
                continue
            attempt = card.get('photo_attempt')
        retry = (attempt or {}).get('retry_after',0)
        if retry > clock:
            delays.append(retry)
        else:
            ready[sku] = card
    return ready, len(ready)+len(delays), min(delays,default=0)


def field_plan(progress, row, *, now, recover=False, nutrition=False):
    try:
        target = photo_target(progress,row)
        if target is not None:
            mode = 'nutrition' if nutrition else ('recover_photo' if recover else 'verify_photo')
            ready,pending,retry_after = field_candidates(target,row['state'],now,mode=mode)
            return {'pending':pending,'ready':len(ready),'retry_after':retry_after if not ready else 0}
    except (OSError, sqlite3.Error):
        return None
    return None


def image_retry_after(error):
    clock = time.time()
    retry = error.response.headers.get('Retry-After','')
    default = clock+CURSOR_FAILURE_COOLDOWN
    if not retry:
        return default
    try:
        stamp = clock+int(retry) if retry.isascii() and retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
        return max(default,stamp) if math.isfinite(stamp) else default
    except (OverflowError, OSError, TypeError, ValueError):
        return default


async def read_photos(http, selected, seconds):
    budget = Budget(len(selected), parent=current_budget.get())
    token = current_budget.set(budget)
    outcomes, failure = {}, {}
    try:
        async with asyncio.timeout(seconds):
            for sku,card in selected.items():
                photo = await verify_photo(http,'amwine',card['photo_candidate'])
                checked = card_observed_time(photo['checked_at'])
                delay = CURSOR_FAILURE_COOLDOWN if photo['state']=='unverified' else FIELD_RECHECK_SECONDS
                outcomes[sku] = photo | {'retry_after':checked+delay}
    except httpx.HTTPStatusError as error:
        reason = failure_code(error)
        failure = {'status':reason, 'http_status':error.response.status_code, 'failure_scope':'source',
                   'retry_after':image_retry_after(error)}
    except (TimeoutError,httpx.TimeoutException):
        failure = {'status':'timeout','failure_scope':'branch'}
    except BudgetExceeded:
        failure = {'status':'request_budget'}
    finally:
        current_budget.reset(token)
    return outcomes, failure, {'used':budget.used,'limit':budget.limit}


def card_field_outcome(page, sku, expected, store, internal_id, *, mode, checked_at):
    if page.status_code in {401,403,429} or 'retry-after' in page.headers:
        raise httpx.HTTPStatusError('Product card source refused verification',
                                   request=page.request,response=page)
    if card_path(str(page.url)) != card_path(expected['url']):
        raise AmwineReadError('product_context_unverified')
    if page.status_code in {404,410}:
        return {'state':'not_found'}
    page.raise_for_status()
    require_selected(page.text,store,internal_id)
    product = product_from_html(page.text)
    if str(product.get('sku')) != sku or native_product_name(product,sku) != expected['name']:
        return {'state':'variant_changed'}
    if mode == 'nutrition':
        from .amwine_nutrition import published_nutrition

        label = published_nutrition(page.text)
        record = amwine_nutrition_record(label.model_dump() if label else None,expected['url'],checked_at)
        return {'state':record['nutrition_status'],'nutrition':record.get('nutrition')}
    if url := native_photo_candidate(product,expected['name']):
        return {'state':'found','candidate_url':url}
    return {'state':'no_accepted_photo'}


async def read_card_fields(target, state, selected, seconds, *, mode):
    store = Store.model_validate(target['store'])
    internal_id = state['am_internal_id']
    outcomes, failure = {}, {}
    budget = Budget(2+len(selected), parent=current_budget.get())
    token = current_budget.set(budget)
    try:
        if budget.remaining() < 3:
            raise BudgetExceeded
        async with asyncio.timeout(seconds):
            async with BudgetClient(timeout=12,follow_redirects=False) as client:
                await select_branch(client,store,internal_id)
                for sku,card in selected.items():
                    page = await client.get(card['url'])
                    checked = now()
                    outcome = card_field_outcome(page,sku,card,store,internal_id,mode=mode,checked_at=checked)
                    outcomes[sku] = outcome | {'checked_at':checked,
                        'retry_after':card_observed_time(checked)+FIELD_RECHECK_SECONDS}
    except httpx.HTTPStatusError as error:
        reason = failure_code(error)
        failure = {'status':reason,'http_status':error.response.status_code,
                   'failure_scope':'source' if reason in ACCESS_STOPS else 'branch',
                   'retry_after':image_retry_after(error)}
    except (TimeoutError,httpx.TimeoutException):
        failure = {'status':'timeout','failure_scope':'branch'}
    except (httpx.RequestError,ValueError) as error:
        failure = {'status':failure_code(error),'failure_scope':'branch'}
    except BudgetExceeded:
        failure = {'status':'request_budget'}
    finally:
        current_budget.reset(token)
    return outcomes,failure,{'used':budget.used,'limit':budget.limit}


async def audit_photos(engine, queue_id, limit, budget_seconds, *, expected_last_attempt, idle_only=False,
                       recover=False):
    return await audit_fields(engine,queue_id,limit,budget_seconds,expected_last_attempt=expected_last_attempt,
                              idle_only=idle_only,mode='recover_photo' if recover else 'verify_photo')


async def audit_nutrition(engine, queue_id, limit, budget_seconds, *, expected_last_attempt, idle_only=False):
    return await audit_fields(engine,queue_id,limit,budget_seconds,expected_last_attempt=expected_last_attempt,
                              idle_only=idle_only,mode='nutrition')


async def audit_fields(engine, queue_id, limit, budget_seconds, *, expected_last_attempt, idle_only, mode):
    if not sales_scope_allowed('amwine','direct'):
        return {'status':'excluded_channel'}
    if idle_only and (engine.search_lock.busy or engine.search_lock.has_waiters):
        return {'status':'busy'}
    field = 'nutrition' if mode=='nutrition' else 'photo'
    if type(limit) is not int or not 1 <= limit <= FIELD_LIMIT or expected_last_attempt is None:
        return {'status':f'amwine_{field}_request_invalid'}
    transport = engine.transport
    async with engine.search_lock, catalog_slot(transport.runtime,transport.background_catalog_lock):
        try:
            return await audit_locked(engine,queue_id,limit,budget_seconds,expected_last_attempt,mode=mode)
        except (OSError,sqlite3.Error):
            return {'status':f'amwine_{field}_store_unavailable'}


async def audit_locked(engine, queue_id, limit, seconds, expected_last_attempt, *, mode):
    queue, transport = engine.catalog_queue,engine.transport
    progress = CatalogProgress(transport.runtime)
    job_id = current_job_id.get()
    if receipt := progress.amwine_photo_audit_receipt(job_id):
        return receipt
    try:
        row = queue.get(queue_id)
    except ValueError:
        return {'status':'cursor_expired'}
    if row['last_attempt'] != expected_last_attempt:
        return {'status':'cursor_already_advanced'}
    if (target := photo_target(progress,row)) is None:
        return {'status':'amwine_nutrition_pass_required' if mode=='nutrition' else 'amwine_photo_pass_required'}
    clock = time.time()
    pause = max(queue.source_retry_after('amwine'),row.get('retry_after',0))
    if pause > clock:
        return {'status':'backoff','retry_after':pause}
    ready,pending,retry_after = field_candidates(target,row['state'],clock,mode=mode)
    result = {'status':FIELD_RESULT[mode],
              'source':'amwine','store_id':target['store']['id'],
              'query':target['query'],'field_audit':{'pending_before_read':pending,'photos_written':0,'attempted':0}}
    if not ready:
        if pending:
            return result | {'status':'backoff','retry_after':retry_after}
        return result | {'field_coverage':amwine_card_fields(target)}

    selected = dict(list(ready.items())[:limit])
    if mode == 'verify_photo':
        outcomes,failure,budget = await read_photos(transport.http,selected,min(30,seconds))
    else:
        outcomes,failure,budget = await read_card_fields(target,row['state'],selected,min(30,seconds),mode=mode)
    result.update(failure,request_budget=budget)
    if failure.get('status') in ACCESS_STOPS:
        queue.pause_source('amwine',failure['retry_after'])
    if not outcomes:
        return result
    saved = queue.save_current_field_audit(row,
        lambda: progress.save_amwine_fields(target,selected,outcomes,result,job_id,mode=mode),
        photo_cursor)
    return saved or {'status':'catalog_generation_changed','request_budget':budget}
