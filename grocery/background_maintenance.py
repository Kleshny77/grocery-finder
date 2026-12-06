"""Drain saved catalog cursors and recover a missed daily check on this Mac."""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .catalog_progress import CatalogProgress, card_observed_time, observation_day, queue_priority
from .catalog_queue import (CatalogQueue, CURSOR_FAILURE_COOLDOWN, can_retry_prices,
                            catalog_cooldown, cursor_channel, magnolia_cursor_scope, magnolia_refresh_due, magnolia_refresh_work,
                            perekrestok_cursor_eligible, scheduled_at)
from .coverage import branch_groups
from .coverage_journal import load_journal
from .deal_watch import (Ledger, ROOT, advance_promotion, promotion_request, run,
                         scheduled_run_due, wait_job, watch_lock)
from .globus_catalog import NAVIGATION_REQUESTS as GLOBUS_NAVIGATION_REQUESTS
from .globus_fields import REQUEST_LIMIT as GLOBUS_FIELD_REQUESTS, pending_field_skus as globus_pending_fields
from .globus_queue import cursor_scope as globus_cursor_scope
from .lenta import PICKUP_CHANNEL as LENTA_PICKUP_CHANNEL
from .lenta_catalog import (MAX_BATCH_CATEGORIES as LENTA_BATCH_SIZE, SCHEDULED_PAGE_REQUESTS as LENTA_PAGE_REQUESTS,
                            category_id as lenta_category_id, unopened_section as lenta_unopened_section)
from .lenta_category_fields import SCHEDULED_FIELD_ITEMS as LENTA_FIELD_ITEMS
from .models import KB_STORE_ID_PATTERN, WINELAB_STORE_ID_PATTERN
from .magnolia_fields import catalogue_field_target, pending_field_skus
from .normalize import distance
from .offer_state import price_refresh_due_at as branch_price_deadline
from .perekrestok_progress import category_cursor_scope as perekrestok_cursor_scope
from .perekrestok_progress import refresh_anchor as perekrestok_refresh_anchor
from .preferences import sales_scope_allowed, source_policy
from .proxy import CatalogStartupError, ensure_server
from .winelab import FIRST_PAGE_REQUESTS as WINELAB_FIRST_PAGE_REQUESTS
from .zones import location_for

INTERVAL_SECONDS = 180
PROBE_COOLDOWN = 45 * 60
JOB_FAILURE_COOLDOWN = CURSOR_FAILURE_COOLDOWN
PRICE_RETRY_INTERVAL = 4
FIELD_AUDIT_SLOT = 2
CATEGORY_REFRESH_INTERVAL = 16
MAGNOLIA_BATCH_SIZE = 3
MAGNOLIA_BATCH_REQUESTS = 10
FIELD_AUDIT_LIMIT = 4
FIELD_AUDIT_REQUESTS = 14
X5_FIELD_AUDIT_LIMIT = 3
X5_FIELD_AUDIT_REQUESTS = 11
PEREKRESTOK_LABEL_REQUESTS = 8
AMWINE_PHOTO_REQUESTS = 4
AMWINE_PHOTO_RECOVERY_REQUESTS = 6
AMWINE_PHOTO_RECOVERY_UNSUPPORTED = 'amwine_photo_recovery_unsupported_until'
AMWINE_NUTRITION_REQUESTS = 6
AMWINE_NUTRITION_ATTEMPT = 'amwine_nutrition'
AMWINE_NUTRITION_CAPABILITY = ('amwine_nutrition_limit','amwine_nutrition_audit_unsupported',
                               'amwine_nutrition_unsupported_until')
FIELD_AUDIT_LIMIT_FIELDS = ('magnolia_field_limit', 'globus_field_limit', 'x5_field_limit',
                            'perekrestok_label_limit', 'amwine_photo_limit', 'amwine_nutrition_limit',
                            'lenta_field_limit', 'winelab_photo_limit')
FIELD_AUDIT_GENERATION_FIELDS = ('globus_field_generation', 'x5_field_generation', 'perekrestok_label_generation')
FIELD_AUDIT_CAPABILITIES = {
    'pyaterochka': ('x5_field_limit', 'x5_field_audit_unsupported', 'x5_fields_unsupported_until'),
    'perekrestok': ('perekrestok_label_limit', 'perekrestok_field_audit_unsupported', 'perekrestok_fields_unsupported_until'),
    'amwine': ('amwine_photo_limit', 'amwine_photo_audit_unsupported', 'amwine_photos_unsupported_until'),
    'winelab': ('winelab_photo_limit', 'winelab_photo_audit_unsupported', 'winelab_photos_unsupported_until'),
    'lenta': ('lenta_field_limit', 'lenta_fields_unsupported', 'lenta_fields_unsupported_until'),
}
FRESH_ACCESS_PROBE_INTERVAL = 6 * 3600
BRANCH_REFRESH_INTERVAL = 15 * 60
WISHLIST_PRICE_INTERVAL = 15 * 60
WISHLIST_PRICE_JOBS = '/api/wishlist/jobs/'
BRANCH_PROBE_COOLDOWN = 6 * 3600
MAGNIT_SCAN_INTERVAL = 15 * 60
MAGNIT_TREE_MIN_BATCH_SIZE = 4
MAGNIT_TREE_MAX_BATCH_SIZE = 8
MAGNIT_FIELD_BATCH_SIZE = 8
MAGNIT_SCAN_JOBS = '/api/promotion-scan-jobs/'
GLOBUS_DISCOVERY_INTERVAL = 24 * 3600
RETAILER_BLOCKS = {'access_check', 'captcha', 'http_forbidden', 'rate_limited', 'network_blocked', 'needs_login',
                   'disabled', 'cooldown', 'catalog_layout_unverified', 'needs_setup'}
JOBS = '/api/catalog-queue/jobs/'
SEARCH_JOBS = '/api/search-jobs/'


def status_path(runtime):
    return Path(runtime) / 'background-maintenance.json'


def read_status(runtime):
    try:
        state = json.loads(status_path(runtime).read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_status(runtime, state):
    path = status_path(runtime)
    temp = path.with_suffix('.tmp')
    fd = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(state, stream, ensure_ascii=False)
    temp.replace(path)


def sample_job_storage(runtime, state, stamp):
    samples = state.get('job_storage_samples', {})
    day = observation_day(stamp)
    if day in samples:
        return
    sizes = {}
    for path in sorted(runtime.glob('*-jobs.sqlite3')):
        try:
            sizes[path.name] = path.stat().st_size
        except OSError:
            continue
        wal = path.with_name(path.name + '-wal')
        try:
            sizes[path.name] += wal.stat().st_size
        except OSError:
            pass
    if sizes:
        samples[day] = {'observed_at': stamp, 'bytes_by_database': sizes, 'total_bytes': sum(sizes.values())}
        state['job_storage_samples'] = {key: samples[key] for key in sorted(samples)[-14:]}


def branch_key(row):
    store = (row.get('state') or {}).get('store') or {}
    return f"{row['source']}:{row.get('store_id') or store.get('id')}"


def select_cursor(rows, cooldowns, observations, *, now, cursor_cooldowns=None,
                  branch_cooldowns=None, source_last_attempts=None, refresh_slot=False):
    from .catalog_queue import lenta_refresh_due

    def priority(row):
        store = row['state'].get('store') or {}
        branch = observations.get(f"{row['source']}:{store.get('id')}", {})
        stamp = (branch.get('last_price_example') or {}).get('observed_at')
        stale = not stamp or now - datetime.fromisoformat(stamp).timestamp() >= 24 * 3600
        return (-(source_last_attempts or {}).get(row['source'], 0),
                queue_priority(row) + (4 if store and stale else 0))

    state={'source_paused_until':cooldowns,'cursor_paused_until':cursor_cooldowns or {},
           'branch_paused_until':branch_cooldowns or {}}
    ready = [row for row in rows if (due:=scheduled_at(row,state)) is not None and due<=now]
    preferred = [row for row in ready
                 if (magnolia_refresh_work(row) or lenta_refresh_due(row) is not None)==refresh_slot]
    return max(preferred or ready, key=priority, default=None)


def select_price_retry(rows, source_cooldowns, cursor_cooldowns, *, now, branch_cooldowns=None):
    state={'source_paused_until':source_cooldowns,'cursor_paused_until':cursor_cooldowns,
           'branch_paused_until':branch_cooldowns or {}}
    eligible = [row for row in rows if (due:=scheduled_at(row,state,retry_prices=True)) is not None and due<=now]
    return min(eligible, key=lambda row: ('price_expired' not in (row.get('unresolved_reasons') or {}).values(),
                                          row.get('price_retry', {}).get('checked_at', 0),
                                          row['last_attempt']), default=None)


def magnolia_batch_target(row):
    from .models import Store
    from .ranking import normalized_address

    cursor = row['state']
    if (row['source'] != 'magnolia' or row['status'] not in {'pending', 'paused', 'complete'}
            or cursor_channel(cursor) != 'direct'):
        return None
    try:
        category = magnolia_cursor_scope(cursor)
        store = Store.model_validate(cursor['store'])
    except (KeyError, TypeError, ValueError):
        return None
    if (category and normalized_address(store.address)
            and store.latitude is not None and abs(store.latitude) <= 90
            and store.longitude is not None and abs(store.longitude) <= 180):
        return category[1], store
    return None


def magnolia_batch_members(primary, rows, state, *, now):
    from .continuation import same_branch

    if not (target := magnolia_batch_target(primary)):
        return []
    path, store = target
    refresh = magnolia_refresh_work(primary)
    paths = {path}
    branches = [store]
    chosen = [primary]
    for row in rows:
        if not (candidate := magnolia_batch_target(row)):
            continue
        path, branch = candidate
        if (path in paths or not all(same_branch(branch, other) for other in branches)
                or magnolia_refresh_work(row) != refresh
                or (due := scheduled_at(row, state)) is None or due > now):
            continue
        chosen.append(row)
        paths.add(path)
        branches.append(branch)
        if len(chosen) == MAGNOLIA_BATCH_SIZE:
            break
    return [{'queue_id': row['id'], 'expected_last_attempt': row['last_attempt']} for row in chosen]


def field_work_key(queue_id, expected_last_attempt, generation=None):
    key = f'{queue_id}:{expected_last_attempt}'
    return f'{key}:{generation}' if generation else key


def field_generation(row):
    if row['source'] == 'pyaterochka':
        return row.get('x5_field_generation')
    if row['source'] == 'perekrestok':
        return perekrestok_refresh_anchor(row['state']['perekrestok_category'])
    return row['state'].get('globus_generation')


def select_field_audit(progress, rows, state, *, now, x5_progress=()):
    ready_sources = {source for source in ('magnolia','globus','pyaterochka','perekrestok','amwine','winelab')
                     if source_policy(source)['scheduled_discovery'] and sales_scope_allowed(source,'direct')}
    if source_policy('lenta')['scheduled_discovery'] and sales_scope_allowed('lenta',LENTA_PICKUP_CHANNEL):
        ready_sources.add('lenta')
    for source, (_, _, unsupported_until) in FIELD_AUDIT_CAPABILITIES.items():
        if source != 'amwine' and state.get(unsupported_until,0) > now:
            ready_sources.discard(source)
    x5 = {item['queue_id']:item for item in x5_progress if isinstance(item,dict) and item.get('queue_id')
          and isinstance(item.get('generation'),str) and re.fullmatch(r'[a-f0-9]{32}',item['generation'])}
    latest = {}
    ambiguous_perekrestok = set()
    for row in rows:
        source = row['source']
        if source not in ready_sources:
            continue
        cursor = row['state']
        if source == 'pyaterochka':
            summary = x5.get(row['id'])
            store_id = (cursor.get('store') or {}).get('id')
            if not summary or not store_id or cursor_channel(cursor)!='direct':
                continue
            if row.get('x5_detail_generation') and row['x5_detail_generation']!=summary['generation']:
                continue
            row = {**row,'x5_field_generation':summary['generation'],'x5_field_progress':summary}
            latest[(source,store_id,row['id'])] = row
            continue
        if source == 'globus' and cursor.get('globus_in_menu') is False:
            continue
        if source == 'perekrestok':
            if not perekrestok_cursor_eligible(cursor):
                continue
            category = perekrestok_cursor_scope(cursor)
        elif source == 'amwine':
            if cursor.get('scope') not in {'category_then_branch_cards','suggestions_then_branch_cards'}:
                continue
            category = cursor.get('am_category') or cursor.get('query')
        elif source == 'winelab':
            if cursor.get('scope')!='search_results' or state.get('winelab_photos_paused_until',0)>now:
                continue
            category = cursor.get('query')
        elif source == 'lenta':
            category = lenta_category_id(cursor)
        else:
            category = globus_cursor_scope(cursor) if source == 'globus' else magnolia_cursor_scope(cursor)
        store_id = (cursor.get('store') or {}).get('id')
        channel = LENTA_PICKUP_CHANNEL if source == 'lenta' else 'direct'
        if not (category and store_id and cursor_channel(cursor)==channel):
            continue
        if source == 'perekrestok':
            _, sap, category_id = category
            key = source,store_id,category_id
            previous = latest.get(key)
            if previous and perekrestok_cursor_scope(previous['state'])[1] != sap:
                ambiguous_perekrestok.add(key)
        else:
            key = source,store_id,category if source in {'globus','amwine','lenta','winelab'} else category[1]
            previous = latest.get(key)
        if previous is None or row['last_attempt'] > previous['last_attempt']:
            latest[key] = row
    attempts = state.get('field_attempts',{})
    def field_attempt(row, *, nutrition=False):
        marker = AMWINE_NUTRITION_ATTEMPT if nutrition else field_generation(row)
        return attempts.get(field_work_key(row['id'],row['last_attempt'],marker),{})

    def last_field_attempt(row):
        stamp = field_attempt(row).get('attempted_at',0)
        if row['source'] == 'amwine':
            stamp = max(stamp,field_attempt(row,nutrition=True).get('attempted_at',0))
        return stamp

    active = ((key,row) for key,row in latest.items() if key not in ambiguous_perekrestok)
    last_source = state.get('field_source_last_attempts',{})
    candidates = sorted(active,key=lambda item: (last_source.get(item[0][0],0),
                                                  last_field_attempt(item[1]),-item[1]['last_attempt']))
    pending = False
    magnolia_indices = {}
    for (source,_,category), row in candidates:
        if source == 'pyaterochka':
            summary = row['x5_field_progress']
            ready = summary.get('field_ready',0)
            waiting = summary.get('field_pending',0)
            pending = pending or (type(waiting) is int and waiting > 0) or (type(ready) is int and ready > 0)
            if type(ready) is not int or ready <= 0:
                continue
            if max(catalog_cooldown(row,state),row.get('retry_after',0),field_attempt(row).get('retry_after',0)) <= now:
                return row, True
            continue
        if source == 'amwine':
            from .amwine_photo_audit import field_plan

            row_ready_at = max(catalog_cooldown(row,state),row.get('retry_after',0))
            if state.get(FIELD_AUDIT_CAPABILITIES['amwine'][2],0) <= now:
                plan = field_plan(progress,row,now=now)
                recovery = (plan is not None and not plan['pending']
                            and state.get(AMWINE_PHOTO_RECOVERY_UNSUPPORTED,0) <= now)
                if recovery:
                    plan = field_plan(progress,row,now=now,recover=True)
                if plan and plan['pending'] > 0:
                    pending = True
                    ready_at = max(row_ready_at,field_attempt(row).get('retry_after',0),plan['retry_after'])
                    if plan['ready'] > 0 and ready_at <= now:
                        return (row | {'amwine_photo_recover':True} if recovery else row), True
            if state.get(AMWINE_NUTRITION_CAPABILITY[2],0) <= now:
                plan = field_plan(progress,row,now=now,nutrition=True)
                if plan and plan['pending'] > 0:
                    pending = True
                    ready_at = max(row_ready_at,field_attempt(row,nutrition=True).get('retry_after',0),plan['retry_after'])
                    if plan['ready'] > 0 and ready_at <= now:
                        return row | {'amwine_nutrition':True}, True
            continue
        if source == 'winelab':
            from .winelab_photo_audit import photo_plan

            plan = photo_plan(progress,row,now=now)
            if plan and plan['pending']:
                pending = True
                if plan['ready'] and max(catalog_cooldown(row,state),row.get('retry_after',0),
                                         field_attempt(row).get('retry_after',0),plan['retry_after']) <= now:
                    return row, True
            continue
        if row['status']!='complete':
            continue
        if source == 'perekrestok':
            from .perekrestok_field_audit import field_plan

            generation = field_generation(row)
            if not isinstance(generation,str) or not re.fullmatch(r'[a-f0-9]{64}',generation):
                continue
            plan = field_plan(progress.path.parent,row,now=now)
            if not plan or plan['generation'] != generation or plan['pending'] <= 0:
                continue
            pending = True
            if max(catalog_cooldown(row,state),row.get('retry_after',0),field_attempt(row).get('retry_after',0),
                   plan['retry_after']) <= now:
                return row, True
            continue
        if source == 'globus':
            target = progress.saved_globus_category(row['state'])
            pending_skus = globus_pending_fields(target) if target else []
        elif source == 'lenta':
            from .lenta_category_fields import pending_targets, saved_category
            from .lenta_photos import LentaPhotos

            target = saved_category(progress,row)
            pending_skus = pending_targets(LentaPhotos(progress.path.parent),target,now) if target else []
        else:
            if (refresh_due := magnolia_refresh_due(row)) is not None and refresh_due<=now:
                continue
            target = catalogue_field_target(progress,row['state'],category,indices=magnolia_indices,clock=now)
            pending_skus = pending_field_skus(target) if target else []
        if not target or not target['end_reached'] or not pending_skus:
            continue
        pending = True
        if max(catalog_cooldown(row,state),row.get('retry_after',0),field_attempt(row).get('retry_after',0)) <= now:
            return row, True
    return None, pending


def get(client, path):
    return client.get(path).raise_for_status().json()


def home_prices(offers):
    home = location_for()
    for offer in offers:
        store = offer['store']
        lat, lon = store.get('latitude'), store.get('longitude')
        if lat is not None and lon is not None:
            metres = distance(home.latitude, home.longitude, lat, lon)
            if metres <= home.radius_m:
                yield {**offer, 'store': {**store, 'distance_m': metres}}


def publish_catalog_batches(queue, batches, ledger, wishlist):
    events = []
    for batch in batches:
        if batch['events_done']:
            continue
        stamp = datetime.fromtimestamp(batch['created'], timezone.utc)
        offers = home_prices(batch['offers'])
        changes = ledger.compare(offers, wishlist, check_wishes=False, as_of=stamp)
        events.extend(row['event_id'] for row in changes['new_deals'])
        queue.acknowledge_batch(batch['id'], 'events')
    return events


def oldest_branch(observations, attempted, paused_sources, *, now):
    home = location_for()
    last_source_attempt = {}
    for key, stamp in attempted.items():
        source, separator, _ = key.partition(':')
        if separator:
            last_source_attempt[source] = max(last_source_attempt.get(source, 0), stamp)
    candidates = []
    for key, observed in observations.items():
        source = observed['source']
        store = observed.get('store') or {}
        sample = observed.get('last_price_example') or {}
        lat, lon = store.get('latitude'), store.get('longitude')
        if (not sample.get('observed_at') or not sample.get('name') or not store.get('address')
                or lat is None or lon is None or source in paused_sources
                or not source_policy(source)['scheduled_discovery']
                or not sales_scope_allowed(source, sample.get('sales_channel'))
                or distance(home.latitude, home.longitude, lat, lon) > home.radius_m
                or now-attempted.get(key, 0) < BRANCH_PROBE_COOLDOWN):
            continue
        deadline = branch_price_deadline(sample)
        if deadline is not None and deadline<=now:
            candidates.append((last_source_attempt.get(source, 0), deadline, key, observed))
    return min(candidates, default=(None, None, None, None))[3]


def unpriced_branch(coverage, state, *, now):
    """Recheck known retailer IDs even when they have never returned a price."""
    closed = {(row['source'], str(row['store_id']))
              for row in coverage['mandatory_progress']['closed_exclusions']}
    attempted = state.get('branch_refresh_attempts') or {}
    candidates = []
    for (source, store_id), group in branch_groups(coverage['stores']).items():
        if (source, store_id) in closed or any(item.get('has_dated_price_example') for item in group):
            continue
        row = next(item for item in group if str(item['id']) == store_id)
        if (source not in {'dixy', 'pyaterochka'} or row.get('identity_status') != 'source_record'
                or row.get('identity_conflict') or row.get('canonical_store_id')
                or None in (row.get('latitude'), row.get('longitude'))
                or not row.get('address')):
            continue
        if (source == 'dixy' and not store_id.isdecimal()
                or source == 'pyaterochka' and not (len(store_id) == 4 and store_id.isalnum())):
            continue
        key = f'{source}:{store_id}'
        last = attempted.get(key, 0)
        if (max(state.get('source_paused_until', {}).get(source, 0),
                state.get('branch_paused_until', {}).get(key, 0)) > now
                or now-last < BRANCH_PROBE_COOLDOWN):
            continue
        candidates.append((last, key, {'source':source, 'store_id':store_id, 'store':row,
                                      'probe_kind':'first_address_price'}))
    return min(candidates, default=(None, None, None))[2]


def finish_catalog_job(runtime, client, state, ledger):
    active = state['active_job']
    first = get(client, JOBS + active['job_id'])
    result = wait_job(client, first, JOBS, 65)
    if active.get('kind') == 'globus_discovery':
        state.pop('active_job')
        return finish_globus_discovery(runtime, state, result)
    field_audit = any(active.get(name) for name in FIELD_AUDIT_LIMIT_FIELDS)
    category_batch = active.get('magnolia_batch') or active.get('lenta_batch',[])
    page = {} if field_audit else result.get('continuation') or {}
    reason = (page.get('stop_reason') or result.get('stop_reason')
              or result.get('error_code') or result.get('status') or 'page_saved')
    scope = page.get('failure_scope') or result.get('failure_scope')
    lenta_branch_failure = (not field_audit and active['source']=='lenta' and scope!='source'
                            and reason in {'context_unverified','lenta_empty_catalog_unverified','lenta_menu_unverified',
                                           'lenta_store_not_verified'})
    if lenta_branch_failure:
        scope = 'branch'
    clock = time.time()
    retry_after = result.get('retry_after',0)
    if type(retry_after) not in (int,float) or not math.isfinite(retry_after):
        retry_after = 0
    if field_audit and active.get('winelab_photo_limit') and scope=='photo':
        state['winelab_photos_paused_until'] = max(state.get('winelab_photos_paused_until',0),retry_after)
    elif reason in RETAILER_BLOCKS and scope != 'branch':
        pauses = state.setdefault('source_paused_until',{})
        source = active['source']
        pauses[source] = max(pauses.get(source,0), clock+PROBE_COOLDOWN, retry_after)
    elif field_audit and (result.get('status') in {'failed','stopped','not_found'} or
                         reason in {'backoff','category_detail_unavailable','context_unverified',
                                    'photo_read_unverified','amwine_photo_store_unavailable',
                                    'amwine_nutrition_store_unavailable','winelab_photo_store_unavailable'}):
        attempt = state.setdefault('field_attempts',{}).setdefault(active['field_work_key'],{})
        attempt['retry_after'] = max(attempt.get('retry_after',0),clock+JOB_FAILURE_COOLDOWN,retry_after)
    elif scope == 'branch' or result.get('status') in {'failed', 'stopped', 'not_found'}:
        cursor_pauses = state.setdefault('cursor_paused_until', {})
        cursor_id = active['queue_id']
        if (stopped := result.get('stop_queue_id')) in {entry['queue_id'] for entry in category_batch}:
            cursor_id = stopped
        cursor_pauses[cursor_id] = max(cursor_pauses.get(cursor_id,0),clock+JOB_FAILURE_COOLDOWN,retry_after)
        if scope == 'branch' and active.get('store_id') and (reason in RETAILER_BLOCKS or lenta_branch_failure):
            branch_pauses = state.setdefault('branch_paused_until', {})
            branch = branch_key(active)
            branch_pauses[branch] = max(branch_pauses.get(branch,0),clock+JOB_FAILURE_COOLDOWN,retry_after)
    discoveries = []
    price_rows = 0
    journal_status = 'field_audit' if field_audit else 'no_pages'
    queue = CatalogQueue(runtime) if not field_audit else None
    batches = queue.batches(job_id=active['job_id']) if queue else []
    if batches:
        price_rows = sum(len(batch['offers']) for batch in batches)
        if any(not batch['events_done'] for batch in batches):
            discoveries = publish_catalog_batches(queue, batches, ledger, get(client, '/api/wishlist?monitor=true&include_items=false'))
        journal_status = 'recorded'
    elif not field_audit and (page.get('pages_read') or result.get('confirmed')) and (search_id := result.get('search_id')):
        try:
            offers = get(client, f'/api/search/{search_id}/catalog-prices')['offers']
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            journal_status = 'price_snapshot_expired'
        else:
            prices = [offer for offer in offers if offer['source'] == active['source']
                      and (offer.get('store') or {}).get('id') == active['store_id']
                      and offer.get('store_context_verified') and not offer.get('price_is_reference_only')]
            price_rows = len(prices)
            findings = ledger.compare(home_prices(prices), get(client, '/api/wishlist?monitor=true&include_items=false'), check_wishes=False)
            discoveries = [row['event_id'] for row in findings['new_deals']]
            journal_status = 'recorded'
    state['last_batch'] = {**active, 'finished_at': time.time(), 'reason': reason,
                           'pages_read': (sum((batch['depth'] or {}).get('pages_read', 0) for batch in batches)
                                          if batches else page.get('pages_read', 0)), 'price_rows': price_rows,
                           'new_deal_event_ids': discoveries, 'journal_status': journal_status,
                           'failure_scope':scope,'timing':result.get('timing')}
    if category_batch:
        state['last_batch']['category_results'] = result.get('category_results', [])
        if not batches:
            state['last_batch']['pages_read'] = result.get('pages_read', 0)
    if active.get('retry_prices'):
        state['last_batch']['price_retry'] = {key: result.get(key, 0) for key in ('checked', 'confirmed', 'remaining')}
    if field_audit:
        state['last_batch'].update(field_audit=result.get('field_audit',{}),
                                   field_coverage=result.get('field_coverage',result.get('catalog_field_coverage',{})))
    state['recent_batches'] = [*state.get('recent_batches', [])[-47:], state['last_batch']]
    state.pop('active_job')
    state['status'] = 'processed'
    save_status(runtime, state)


def finish_globus_discovery(runtime, state, result):
    clock = time.time()
    status = result.get('status') or 'no_job_started'
    retry_after = result.get('retry_after', 0)
    if type(retry_after) not in (int,float) or not math.isfinite(retry_after):
        retry_after = 0
    remaining = result.get('remaining_due', 0)
    if status in RETAILER_BLOCKS:
        paused = state.setdefault('source_paused_until', {})
        deadline = max(clock + PROBE_COOLDOWN, retry_after, paused.get('globus', 0))
        paused['globus'] = deadline
    elif result.get('failure_scope') == 'branch' and result.get('store_id'):
        key = branch_key({'source':'globus','store_id':result['store_id']})
        paused = state.setdefault('branch_paused_until', {})
        paused[key] = max(clock + JOB_FAILURE_COOLDOWN, retry_after, paused.get(key, 0))
        deadline = clock + INTERVAL_SECONDS if remaining > 1 else paused[key]
    elif status in {'busy','backoff'}:
        deadline = max(clock + INTERVAL_SECONDS, retry_after)
    elif status in {'categories_queued','discovery_current','no_nearby_stores'}:
        deadline = clock + (INTERVAL_SECONDS if remaining > 0 else GLOBUS_DISCOVERY_INTERVAL)
        if status == 'discovery_current' and type(next_due := result.get('next_due_at')) in (int,float):
            deadline = max(clock + INTERVAL_SECONDS, min(deadline, next_due))
    else:
        deadline = clock + JOB_FAILURE_COOLDOWN
    state['globus_discovery'] = {
        'finished_at': clock, 'next_attempt_at': deadline, 'status': status,
        'store_id': result.get('store_id'),'scoped_branch_count': result.get('scoped_branch_count',0),
        'remaining_due': remaining,'categories_queued': len(result.get('categories') or ()),
        'request_budget': result.get('request_budget'),
    }
    state['status'] = status
    save_status(runtime, state)


def prepare_catalog_attempt(runtime, state):
    from .catalog_queue import perekrestok_refresh_due
    from .perekrestok_progress import menu_candidate_cursor_scope

    clock = time.time()
    for key in ('source_paused_until', 'cursor_paused_until', 'branch_paused_until'):
        state[key] = {identity: until for identity, until in state.get(key, {}).items() if until > clock}
    if ((runtime / 'location.json').is_file() and source_policy('globus')['scheduled_discovery']
            and sales_scope_allowed('globus','direct')
            and not state['source_paused_until'].get('globus')
            and state.get('globus_discovery', {}).get('next_attempt_at', 0) <= clock):
        return {'attempt_key': uuid.uuid4().hex, 'kind':'globus_discovery', 'source':'globus', 'created_at':clock,
                'request': {'globus_discovery':True,'idle_only':True,'budget_seconds':45,
                            'max_requests':GLOBUS_NAVIGATION_REQUESTS+1}}
    queue = CatalogQueue(runtime)
    if (pause := queue.source_retry_after('lenta')) > clock:
        state['source_paused_until']['lenta'] = max(pause,state['source_paused_until'].get('lenta',0))
    rows = queue.rows()
    if seeded := queue.seed_lenta_category(rows,state,clock=clock):
        rows = [row for row in rows if row['id']!=seeded['id']] + [seeded]
    branches = load_journal(runtime / 'coverage-observations.json')['branches']
    next_batch = state.get('batches_started', 0)+1
    row = select_cursor(rows, state['source_paused_until'], branches,
                        now=clock, cursor_cooldowns=state['cursor_paused_until'],
                        branch_cooldowns=state['branch_paused_until'],
                        source_last_attempts=state.get('source_last_attempts'),
                        refresh_slot=next_batch % CATEGORY_REFRESH_INTERVAL == 1)
    retry = None
    if row is None or next_batch % PRICE_RETRY_INTERVAL == 0:
        retry = select_price_retry(rows, state['source_paused_until'],
                                   state['cursor_paused_until'], now=clock, branch_cooldowns=state['branch_paused_until'])
        row = retry or row
    field, pending_fields = None, False
    if row is None or next_batch % PRICE_RETRY_INTERVAL == FIELD_AUDIT_SLOT:
        x5_rows = [row for row in rows if row['source']=='pyaterochka' and row.get('x5_detail_generation')]
        field, pending_fields = select_field_audit(CatalogProgress(runtime),rows,state,now=clock,
                                                  x5_progress=queue.x5_detail_progress(x5_rows) if x5_rows else ())
        if field:
            row, retry = field, None
    if not row:
        pending_pages = any(scheduled_at(r,state) is not None
                            or scheduled_at(r,state,retry_prices=True) is not None for r in rows)
        state['status'] = 'backoff' if pending_pages or pending_fields else 'empty'
        return
    request = {'queue_id':row['id'],'budget_seconds':60,'idle_only':True,'retry_prices':retry is not None,
               'expected_last_attempt':row['last_attempt']}
    if field and row['source'] == 'pyaterochka':
        request.update(x5_field_limit=X5_FIELD_AUDIT_LIMIT,max_requests=X5_FIELD_AUDIT_REQUESTS,
                       x5_field_generation=row['x5_field_generation'])
    elif field and row['source'] == 'globus':
        request.update(globus_field_limit=FIELD_AUDIT_LIMIT,max_requests=GLOBUS_FIELD_REQUESTS,
                       globus_field_generation=row['state']['globus_generation'])
    elif field and row['source'] == 'perekrestok':
        request.update(perekrestok_label_limit=FIELD_AUDIT_LIMIT,max_requests=PEREKRESTOK_LABEL_REQUESTS,
                       perekrestok_label_generation=field_generation(row))
    elif field and row['source'] == 'lenta':
        request.update(lenta_field_limit=LENTA_FIELD_ITEMS,max_requests=2*LENTA_FIELD_ITEMS)
    elif field and row['source'] == 'amwine' and row.get('amwine_nutrition'):
        request.update(amwine_nutrition_limit=FIELD_AUDIT_LIMIT,max_requests=AMWINE_NUTRITION_REQUESTS)
    elif field and row['source'] == 'amwine':
        request.update(amwine_photo_limit=AMWINE_PHOTO_REQUESTS,max_requests=AMWINE_PHOTO_REQUESTS)
        if row.get('amwine_photo_recover'):
            request.update(amwine_photo_recover=True,max_requests=AMWINE_PHOTO_RECOVERY_REQUESTS)
    elif field and row['source'] == 'winelab':
        request.update(winelab_photo_limit=FIELD_AUDIT_LIMIT,max_requests=FIELD_AUDIT_LIMIT)
    elif field:
        request.update(magnolia_field_limit=FIELD_AUDIT_LIMIT,max_requests=FIELD_AUDIT_REQUESTS)
    elif (menu_candidate_cursor_scope(row['state']) or perekrestok_refresh_due(row) is not None
          or magnolia_refresh_work(row)):
        request.update(max_pages=1,max_requests=6)
    elif lenta_category_id(row['state']) is not None:
        request.update(max_pages=1,max_requests=LENTA_PAGE_REQUESTS)
    else:
        request.update(max_pages=3,max_requests=100)
    attempt = {'attempt_key': uuid.uuid4().hex, 'number': next_batch, 'request':request,
               'source': row['source'], 'store_id': (row['state'].get('store') or {}).get('id'),
               'created_at': clock}
    if not field and not retry and row['source'] == 'magnolia':
        members = magnolia_batch_members(row, rows, state, now=clock)
        if len(members) > 1:
            batch_request = {key: value for key, value in request.items()
                             if key not in {'queue_id', 'expected_last_attempt'}}
            batch_request.update(magnolia_batch=members,max_pages=1,max_requests=MAGNOLIA_BATCH_REQUESTS)
            attempt.update(queue_id=row['id'], single_request=request, request=batch_request)
    return attempt


def catalog_source_capability(client, source):
    response = client.get('/api/shopping-capabilities')
    if response.status_code == 404:
        return {}
    capabilities = response.raise_for_status().json()
    catalog = capabilities.get('catalog_category_queue') if isinstance(capabilities, dict) else None
    capability = catalog.get(source) if isinstance(catalog, dict) else None
    return capability if isinstance(capability, dict) else {}


def supports_globus_discovery(client):
    return catalog_source_capability(client, 'globus').get('discovery_field') == 'globus_discovery'


def supports_magnolia_batch(client, size):
    capability = catalog_source_capability(client, 'magnolia')
    limit = capability.get('max_batch_categories')
    return capability.get('category_batch') == 'magnolia_batch' and type(limit) is int and size <= limit


def plan_lenta_batch(runtime, client, state, attempt):
    from .deep_catalog import branch_matches

    request = attempt['request']
    if attempt['source']!='lenta' or request.get('retry_prices') or request.get('lenta_field_limit'):
        return
    queue = CatalogQueue(runtime)
    try:
        primary = queue.get(request['queue_id'])
    except ValueError:
        return
    if primary['last_attempt']!=request['expected_last_attempt'] or not lenta_unopened_section(primary):
        return
    capability = catalog_source_capability(client,'lenta')
    max_categories = capability.get('max_batch_categories')
    if capability.get('category_batch')!='lenta_batch' or type(max_categories) is not int or max_categories<2:
        return
    limit = min(LENTA_BATCH_SIZE,max_categories)
    store = primary['state']['store']
    clock = time.time()
    rows = queue.rows()
    members = [primary] + [row for row in rows if row['id']!=primary['id'] and lenta_unopened_section(row)
                           and branch_matches(row['state']['store'],store)
                           and (due := scheduled_at(row,state)) is not None and due<=clock]
    while len(members)<limit:
        sibling = queue.seed_lenta_category(rows,state,clock=clock,alongside=store)
        if sibling is None or any(row['id']==sibling['id'] for row in members):
            break
        rows = [row for row in rows if row['id']!=sibling['id']] + [sibling]
        members.append(sibling)
    if len(members)>1:
        batch_request = {key:value for key,value in request.items() if key not in {'queue_id','expected_last_attempt'}}
        batch_request['lenta_batch'] = [{'queue_id':row['id'],'expected_last_attempt':row['last_attempt']}
                                      for row in members[:limit]]
        attempt.update(queue_id=primary['id'],request=batch_request)


def supports_field_audit(client, source, request_field, *, recovery=False):
    capability = catalog_source_capability(client, source)
    capability_field = 'nutrition_audit_limit' if request_field == AMWINE_NUTRITION_CAPABILITY[0] else 'field_audit_limit'
    return (capability.get(capability_field)==request_field
            and (not recovery or capability.get('field_audit_recover')=='amwine_photo_recover'))


def catalog_tick(runtime, client, state, ledger):
    if state.get('active_job'):
        return finish_catalog_job(runtime, client, state, ledger)
    attempt = state.get('pending_start') or prepare_catalog_attempt(runtime, state)
    if not attempt:
        return
    if attempt.get('kind') == 'globus_discovery' and not supports_globus_discovery(client):
        state.pop('pending_start', None)
        finish_globus_discovery(runtime, state, {'status':'globus_discovery_unsupported'})
        attempt = prepare_catalog_attempt(runtime, state)
        if not attempt:
            state['status'] = 'globus_discovery_unsupported'
            return
    # A persisted start already passed capability admission. Retry its exact
    # idempotent request after a lost response rather than replacing that job.
    while not state.get('pending_start') and (capability := FIELD_AUDIT_CAPABILITIES.get(attempt['source'])):
        if AMWINE_NUTRITION_CAPABILITY[0] in attempt['request']:
            capability = AMWINE_NUTRITION_CAPABILITY
        request_field, unsupported_status, unsupported_until = capability
        recovery = attempt['request'].get('amwine_photo_recover',False)
        if request_field not in attempt['request'] or supports_field_audit(
                client,attempt['source'],request_field,recovery=recovery):
            break
        if recovery:
            unsupported_until = AMWINE_PHOTO_RECOVERY_UNSUPPORTED
            unsupported_status = 'amwine_photo_recovery_unsupported'
        state[unsupported_until] = time.time()+INTERVAL_SECONDS
        state['status'] = unsupported_status
        save_status(runtime,state)
        attempt = prepare_catalog_attempt(runtime,state)
        if not attempt:
            state['status'] = unsupported_status
            save_status(runtime,state)
            return
    if not state.get('pending_start'):
        if (batch := attempt['request'].get('magnolia_batch')):
            single = attempt.pop('single_request')
            if not supports_magnolia_batch(client, len(batch)):
                attempt['request'] = single
                attempt.pop('queue_id')
        else:
            plan_lenta_batch(runtime,client,state,attempt)
        state['pending_start'] = attempt
        state['status'] = 'starting'
        save_status(runtime, state)
    discovery = attempt.get('kind') == 'globus_discovery'
    primary_queue_id = attempt.get('queue_id', attempt['request'].get('queue_id'))
    response = client.post('/api/catalog-queue/continue', json=attempt['request'],
                           headers={'Idempotency-Key': attempt['attempt_key']})
    if response.status_code in {409, 422}:
        state.pop('pending_start', None)
        if discovery:
            return finish_globus_discovery(runtime, state, {'status':'start_rejected'})
        retry_after = time.time() + JOB_FAILURE_COOLDOWN
        if attempt['request'].get('winelab_photo_limit'):
            key = field_work_key(primary_queue_id,attempt['request']['expected_last_attempt'])
            state.setdefault('field_attempts', {}).setdefault(key,{})['retry_after'] = retry_after
        else:
            state.setdefault('cursor_paused_until', {})[primary_queue_id] = retry_after
        state.update(status='start_rejected', error=f'HTTP {response.status_code}')
        save_status(runtime, state)
        return
    start = response.raise_for_status().json()
    if not start.get('job_id'):
        state.pop('pending_start', None)
        if discovery:
            return finish_globus_discovery(runtime,state,start)
        state['status'] = start.get('status', 'no_job_started')
        return
    if discovery:
        state['active_job'] = {'job_id':start['job_id'],'kind':'globus_discovery',
                               'source':attempt['source'],'started_at':attempt['created_at']}
        state.pop('pending_start')
        state['status'] = 'running'
        state.setdefault('source_last_attempts', {})['globus'] = attempt['created_at']
        save_status(runtime, state)
        return finish_catalog_job(runtime,client,state,ledger)
    state['active_job'] = {'job_id': start['job_id'], 'queue_id': primary_queue_id,
                           'source': attempt['source'], 'store_id': attempt['store_id'],
                           'retry_prices': attempt['request']['retry_prices'],
                           'started_at': attempt['created_at']}
    for mode in ('magnolia_batch','lenta_batch'):
        if batch := attempt['request'].get(mode):
            state['active_job'][mode] = batch
    field_params = {name:attempt['request'][name] for name in FIELD_AUDIT_LIMIT_FIELDS
                    if name in attempt['request']}
    if field_params:
        generations = {name:attempt['request'][name] for name in FIELD_AUDIT_GENERATION_FIELDS if name in attempt['request']}
        marker = (AMWINE_NUTRITION_ATTEMPT if 'amwine_nutrition_limit' in field_params
                  else next(iter(generations.values()),None))
        key = field_work_key(primary_queue_id,attempt['request']['expected_last_attempt'],marker)
        state['active_job'].update(field_params | generations,field_work_key=key)
        if attempt['request'].get('amwine_photo_recover'):
            state['active_job']['amwine_photo_recover'] = True
        attempts = state.setdefault('field_attempts', {})
        attempts[key] = {'attempted_at':attempt['created_at']}
        state.setdefault('field_source_last_attempts',{})[attempt['source']] = attempt['created_at']
        if len(attempts) > 500:
            state['field_attempts'] = dict(sorted(attempts.items(), key=lambda entry: entry[1].get('attempted_at',0))[-500:])
    state.pop('pending_start', None)
    state['status'] = 'running'
    state['batches_started'] = attempt['number']
    if not field_params.get('winelab_photo_limit'):
        state.setdefault('source_last_attempts', {})[attempt['source']] = attempt['created_at']
    save_status(runtime, state)
    finish_catalog_job(runtime, client, state, ledger)


def start_or_poll_probe(runtime, client, state, probe):
    if job_id := probe.get('job_id'):
        return get(client, f'{SEARCH_JOBS}{job_id}?wait_seconds=0')
    response = client.post(SEARCH_JOBS+'start?wait_seconds=0', json=probe['request'],
                           headers={'Idempotency-Key': probe['attempt_key']}).raise_for_status().json()
    if job_id := response.get('job_id'):
        probe['job_id'] = job_id
        save_status(runtime, state)
    if response.get('status') == 'busy':
        state['status'] = 'busy'
    return response


def poll_fresh_access(runtime, client, state):
    """A blocked Fresh cannot produce a cursor until the home catalog opens again."""
    probe = state.get('fresh_access_probe') or {}
    if not (probe.get('job_id') or probe.get('request')):
        request = {
            'query': 'молоко', 'sources': ['ozon_fresh'], 'location': {'radius_m': 3000},
            'catalog_only': True, 'refresh': True, 'verified_only': True,
            'per_source_limit': 10, 'budget_seconds': 65, 'max_requests': 45,
        }
        probe = {'request': request, 'attempt_key': 'fresh-probe-'+uuid.uuid4().hex, 'started_at': time.time()}
        state['fresh_access_probe'] = probe
        save_status(runtime, state)
    start = start_or_poll_probe(runtime, client, state, probe)
    if start.get('status') == 'busy':
        return
    result = wait_job(client, start, SEARCH_JOBS, 80)
    if result.get('stop_reason') == 'process_interrupted' or result.get('status') == 'not_found':
        state.pop('fresh_access_probe', None)
        state['status'] = 'retry_next_tick'
        return
    info = next((row for row in result.get('sources', []) if row['source']=='ozon_fresh'), {})
    state['fresh_access_probe'] = {
        'finished_at': time.time(), 'status': info.get('status') or result.get('status') or 'unverified',
        'reason': info.get('error_code'), 'address_prices': (info.get('last_check') or {}).get('address_catalog_offer_count') or 0,
    }
    state['status'] = 'fresh_access_checked'


def start_magnit_job(runtime, client, state, active, running_status):
    if job_id := active.get('job_id'):
        return get(client,MAGNIT_SCAN_JOBS+job_id)
    start = client.post(MAGNIT_SCAN_JOBS+'start',json=active['request'],
                        headers={'Idempotency-Key':active['attempt_key']}).raise_for_status().json()
    if job_id := start.get('job_id'):
        active['job_id'] = job_id
        state['status'] = running_status
        save_status(runtime,state)
    return start


def scan_magnit_tick(runtime, client, state, ledger):
    active = state.get('active_magnit_scan')
    if not active:
        request = promotion_request(ledger,'magnit')
        request.update(max_stores=1,max_pages=min(request['max_pages'],8),budget_seconds=60,max_requests=36)
        active = {'attempt_key':'magnit-catalog-'+uuid.uuid4().hex,'request':request}
        state['active_magnit_scan'] = active
        save_status(runtime,state)
    start = start_magnit_job(runtime,client,state,active,'magnit_catalog_running')
    if start.get('status') == 'busy':
        return
    result = wait_job(client,start,MAGNIT_SCAN_JOBS,75)
    events = []
    if result.get('status')=='complete':
        if prices := list(home_prices(result.get('offers',[]))):
            events = ledger.compare(prices,get(client,'/api/wishlist?monitor=true&include_items=false'),check_wishes=False)['new_deals']
        advance_promotion(ledger,active['request'],result)
    state['last_magnit_scan_at'] = time.time()
    state['last_magnit_scan'] = {'job_id':active.get('job_id'),'status':result.get('status'),'stop_reason':result.get('stop_reason'),
        'priced_promotions':result.get('payable_offers',0),'new_deal_event_ids':[x['event_id'] for x in events],
        'branches':[{k:b.get(k) for k in ('store_id','address','scan')} for b in result.get('branches',[])]}
    state.pop('active_magnit_scan')
    state['status'] = 'magnit_catalog_checked'


def magnit_tree_branch(coverage, state, *, clock, for_fields=False):
    closed = {str(row['store_id']) for row in coverage['mandatory_progress']['closed_exclusions'] if row['source']=='magnit'}
    preferred = state.get('magnit_tree_store')
    deferred = state.get('magnit_tree_deferred', {})
    paused = state.get('branch_paused_until', {})
    candidates = []
    previous_rank = None
    for (source, store_id), group in branch_groups(coverage['stores']).items():
        if source != 'magnit' or not re.fullmatch(r'[0-9]{1,14}',store_id) or store_id in closed:
            continue
        row = next(item for item in group if str(item['id'])==store_id)
        if (row.get('identity_status') != 'source_record' or row.get('identity_conflict') or row.get('canonical_store_id')
                or not row.get('policy',{}).get('connection_required') or not row.get('address')
                or None in (row.get('latitude'),row.get('longitude'))):
            continue
        metres = row.get('distance_m')
        rank = (metres is None, metres or 0, store_id)
        if store_id == preferred:
            previous_rank = rank
        if (paused.get('magnit:'+store_id,0)>clock
                or deferred.get(store_id,0)>clock and not (for_fields and store_id==preferred)):
            continue
        candidates.append((rank,row))
    last_batch = state.get('last_magnit_tree',{})
    continue_before = last_batch.get('continue_before')
    if continue_before is None:
        # A journal from before this field may still have an open pass.
        legacy_pending = last_batch.get('status')=='partial' and last_batch.get('pending_categories',0)>0
        interrupted = last_batch.get('stop_reason')=='process_interrupted'
        continue_before = last_batch.get('finished_at',0)+2*INTERVAL_SECONDS if legacy_pending or interrupted else 0
    if for_fields or continue_before>clock:
        return min(candidates,key=lambda item:(item[0]!=previous_rank,item[0]),default=(None,None))[1]
    return min(candidates,key=lambda item:(previous_rank is not None and item[0]<=previous_rank,item[0]),
               default=(None,None))[1]


def magnit_tree_continuation_deadline(partial_categories, *, clock, recoverable_order, interrupted):
    from .magnit_scan import UNVERSIONED_RESUME_SECONDS

    next_ticks = clock + 2 * INTERVAL_SECONDS
    deadlines = [next_ticks] if recoverable_order or interrupted else []
    for row in partial_categories:
        observed = card_observed_time(row.get('first_observed_at'))
        if observed is None or observed>clock:
            deadlines.append(next_ticks)
        else:
            deadlines.append(observed+UNVERSIONED_RESUME_SECONDS)
    return max(deadlines,default=0)


def finish_magnit_fields(state, active, result, *, clock, pause):
    branch = active['store_id']
    reason = result.get('stop_reason') or result.get('error_code')
    fields_only = state.get('magnit_tree_deferred',{}).get(branch,0)>clock
    if reason in {'field_snapshot_no_longer_current','snapshot_context_changed','category_context_mismatch','catalog_tree_changed'}:
        state.get('magnit_tree_deferred',{}).pop(branch,None)
        fields_only = False
    interrupted = reason=='process_interrupted'
    attempted = result.get('details_attempted',0)
    state['magnit_tree_fields_due'] = interrupted or pause>clock or (fields_only and attempted>0 and not reason)
    delay = INTERVAL_SECONDS if state['magnit_tree_fields_due'] else MAGNIT_SCAN_INTERVAL-INTERVAL_SECONDS
    state['magnit_tree_next_at'] = max(pause,clock+delay)
    snapshot = result.get('snapshot') or {}
    state['last_magnit_fields'] = {'store_id':branch,'job_id':active.get('job_id'),'finished_at':clock,
                                   'snapshot_id':active['request']['snapshot_id'],
                                   'category_id':active['request']['snapshot_category_id'],
                                   'status':result.get('status'),'stop_reason':reason,'attempted_cards':attempted,
                                   'field_coverage':snapshot.get('field_coverage'),
                                   'nutrition_evidence':snapshot.get('nutrition_evidence')}
    if pause>clock:
        state['last_magnit_fields']['retry_after'] = pause
    state['status'] = 'magnit_fields_checked'


def scan_magnit_tree_tick(runtime, client, state):
    active = state.get('active_magnit_tree')
    if not active:
        clock = time.time()
        pause = max(CatalogQueue(runtime).source_retry_after('magnit'),state.get('source_paused_until',{}).get('magnit',0))
        if pause>clock:
            state['magnit_tree_next_at'] = pause
            return
        state['magnit_tree_next_at'] = clock+MAGNIT_SCAN_INTERVAL
        capability = catalog_source_capability(client,'magnit')
        batch_limit = capability.get('max_batch_categories')
        if (capability.get('request_field') != 'snapshot_next_categories' or capability.get('endpoint') != MAGNIT_SCAN_JOBS+'start'
                or type(batch_limit) is not int or batch_limit < MAGNIT_TREE_MIN_BATCH_SIZE):
            state['status'] = 'magnit_tree_unsupported'
            return
        coverage = get(client,'/api/coverage')
        field_request = None
        if (state.get('magnit_tree_fields_due') is True
                and capability.get('field_audit_mode')=='snapshot_automatic_details'):
            from .magnit_field_jobs import next_magnit_field_job

            branch = magnit_tree_branch(coverage,state,clock=clock,for_fields=True)
            if branch:
                field_request = next_magnit_field_job(runtime,branch)
        if not field_request:
            state['magnit_tree_fields_due'] = False
            branch = magnit_tree_branch(coverage,state,clock=clock)
        if not branch:
            state['status'] = 'magnit_tree_no_branch'
            return
        request = {'source':'magnit','store_ids':[str(branch['id'])],'record_snapshot':True,
                   'budget_seconds':60,'max_requests':36,
                   'location':{'latitude':branch['latitude'],'longitude':branch['longitude'],
                               'address':branch['address'],'radius_m':100}}
        if field_request:
            request.update(field_request,snapshot_detail_limit=MAGNIT_FIELD_BATCH_SIZE,
                           snapshot_verify_photos=True,snapshot_automatic_details=True,max_pages=1)
        else:
            request.update(snapshot_next_categories=min(batch_limit,MAGNIT_TREE_MAX_BATCH_SIZE),max_pages=4)
        active = {'store_id':str(branch['id']),'attempt_key':'magnit-tree-'+uuid.uuid4().hex,'request':request}
        state['active_magnit_tree'] = active
        state['status'] = 'magnit_fields_running' if field_request else 'magnit_tree_running'
        save_status(runtime,state)
    field_job = active['request'].get('snapshot_automatic_details') is True
    running = 'magnit_fields_running' if field_job else 'magnit_tree_running'
    start = start_magnit_job(runtime,client,state,active,running)
    if start.get('status') == 'busy':
        return
    result = wait_job(client,start,MAGNIT_SCAN_JOBS,75)
    clock = time.time()
    pause = CatalogQueue(runtime).source_retry_after('magnit')
    if pause>clock:
        paused = state.setdefault('source_paused_until',{})
        paused['magnit'] = max(paused.get('magnit',0),pause)
    if field_job:
        finish_magnit_fields(state,active,result,clock=clock,pause=pause)
        state.pop('active_magnit_tree')
        save_status(runtime,state)
        return
    interrupted = result.get('stop_reason')=='process_interrupted'
    progress = result.get('partial') if interrupted else result
    categories = (progress or {}).get('categories',[])
    menu_reconfirmed = result.get('menu_reconfirmed') is True
    completed = sum(row.get('state')=='read' for row in categories) if menu_reconfirmed else 0
    age_filtered = sum(row.get('stop_reason')=='variants_excluded_by_age_filter' for row in categories) if menu_reconfirmed else 0
    resumable = [row for row in categories if row.get('state')=='partial'
                 and type(row.get('next_unread_offset')) is int and row['next_unread_offset']>0]
    recoverable_order = menu_reconfirmed and any(row.get('alternate_sort_pending') for row in categories)
    reason = result.get('stop_reason') or result.get('error_code')
    branch = active['store_id']
    deferred = {key:until for key,until in state.get('magnit_tree_deferred',{}).items() if until>clock}
    if pause<=clock and reason!='source_paused' and not (resumable or recoverable_order or completed or age_filtered or interrupted):
        # A saturated or unverified branch must not take every future slot.
        deferred[branch] = clock+(BRANCH_PROBE_COOLDOWN if reason=='category_gaps_require_review'
                                  or result.get('selected_category_ids')==[] else JOB_FAILURE_COOLDOWN)
    state['magnit_tree_deferred'] = deferred
    state['magnit_tree_store'] = branch
    state['magnit_tree_fields_due'] = menu_reconfirmed and not (resumable or recoverable_order or interrupted)
    early = resumable or recoverable_order or interrupted or state['magnit_tree_fields_due']
    state['magnit_tree_next_at'] = max(pause,clock+(INTERVAL_SECONDS if early else MAGNIT_SCAN_INTERVAL))
    state['last_magnit_tree'] = {'store_id':branch,'job_id':active.get('job_id'),'finished_at':clock,'status':result.get('status'),
                                 'stop_reason':reason,'completed_categories':completed,
                                 'age_filtered_categories':age_filtered,
                                 'pending_categories':len((progress or {}).get('pending_category_ids',[])),
                                 'menu_reconfirmed':menu_reconfirmed,
                                 'continue_before':magnit_tree_continuation_deadline(
                                     resumable,clock=clock,recoverable_order=recoverable_order,interrupted=interrupted)}
    if pause>clock:
        state['last_magnit_tree']['retry_after'] = pause
    state.pop('active_magnit_tree')
    state['status'] = 'magnit_tree_checked'
    save_status(runtime,state)


def refresh_branch(runtime, client, state, ledger):
    active = state.get('active_branch_refresh')
    if not active:
        now = time.time()
        attempted = state.setdefault('branch_refresh_attempts', {})
        paused = {source for source, until in state.get('source_paused_until', {}).items() if until > now}
        branches = load_journal(runtime / 'coverage-observations.json')['branches']
        coverage = get(client, '/api/coverage')
        closed = {f"{row['source']}:{row['store_id']}" for row in coverage['mandatory_progress']['closed_exclusions']}
        branches = {key: value for key, value in branches.items() if key not in closed
                    and state.get('branch_paused_until', {}).get(key, 0) <= now}
        unpriced = unpriced_branch(coverage,state,now=now)
        stale = oldest_branch(branches,attempted,paused,now=now)
        last_kind = (state.get('last_branch_refresh') or {}).get('probe_kind')
        row = (unpriced or stale) if last_kind=='stale_price' else (stale or unpriced)
        if not row:
            state['branch_refresh_at'] = now
            return
        store = row['store']
        source = row['source']
        sample = row.get('last_price_example')
        if source=='dixy' and sample and (queue_id := CatalogQueue(runtime).enqueue_dixy_price_refresh(row)):
            attempted[f'{source}:{row["store_id"]}'] = now
            state['branch_refresh_at'] = now
            state['last_branch_refresh'] = {'source':source, 'store_id':str(row['store_id']),
                                            'probe_kind':'stale_price', 'status':'queued',
                                            'queue_id':queue_id, 'price_rows':0}
            state['status'] = 'branch_refresh_queued'
            save_status(runtime,state)
            return
        request = {
            'sources': [source], 'query': sample['name'][:150] if sample else 'хлеб',
            'location': {'latitude': store['latitude'], 'longitude': store['longitude'],
                         'address': store['address'], 'radius_m': 100},
            'catalog_only': True, 'refresh': True, 'verified_only': True, 'allow_loyalty': True,
            'per_source_limit': 10, 'budget_seconds': 65, 'max_requests': 45,
        }
        if source == 'pyaterochka' and len(str(store['id'])) == 4 and str(store['id']).isalnum():
            request['pyaterochka_store'] = str(store['id'])
        if source == 'krasnoe_beloe' and re.fullmatch(KB_STORE_ID_PATTERN, str(row['store_id'])):
            request['kb_store_id'] = str(row['store_id'])
        if source == 'winelab' and re.fullmatch(WINELAB_STORE_ID_PATTERN, str(row['store_id'])):
            request['winelab_store_id'] = str(row['store_id'])
            request['max_requests'] = WINELAB_FIRST_PAGE_REQUESTS
        active = {'request':request,'attempt_key':'branch-probe-'+uuid.uuid4().hex,'started_at':now,
                  'source':source,'store_id':str(row['store_id']),'probe_kind':row.get('probe_kind','stale_price')}
        state['active_branch_refresh'] = active
        state['status'] = 'branch_refresh_running'
        save_status(runtime, state)
    start = start_or_poll_probe(runtime, client, state, active)
    if start.get('status') == 'busy':
        return
    result = wait_job(client, start, SEARCH_JOBS, 80)
    if result.get('stop_reason') == 'process_interrupted' or result.get('status') == 'not_found':
        state.pop('active_branch_refresh', None)
        state['status'] = 'retry_next_tick'
        return
    match = next((row for row in result.get('sources', []) if row['source'] == active['source']), {})
    prices = []
    unconfirmed_prices = 0
    if search_id := result.get('search_id'):
        try:
            offers = get(client, f'/api/search/{search_id}/catalog-prices')['offers']
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
        else:
            checked_at = time.time()
            for offer in offers:
                if (offer['source'] != active['source'] or (offer.get('store') or {}).get('id') != active['store_id']
                        or not offer.get('store_context_verified') or offer.get('price_is_reference_only')
                        or offer.get('price_audience') == 'personal'
                        or not sales_scope_allowed(active['source'],offer.get('sales_channel'))):
                    continue
                observed_at = card_observed_time(offer.get('observed_at'))
                deadline = branch_price_deadline(offer)
                if (offer.get('cache_hit') or observed_at is None or observed_at<active.get('started_at',0)
                        or observed_at>checked_at or deadline<=checked_at):
                    unconfirmed_prices += 1
                    continue
                prices.append(offer)
            if prices:
                ledger.compare(home_prices(prices), get(client, '/api/wishlist?monitor=true&include_items=false'), check_wishes=False)
    clock = time.time()
    evidence = (match.get('last_check') or {}).get('browser_evidence') or {}
    if match.get('error_code') in RETAILER_BLOCKS or match.get('status') in RETAILER_BLOCKS:
        if evidence.get('failure_scope') == 'branch':
            state.setdefault('branch_paused_until', {})[branch_key(active)] = clock+JOB_FAILURE_COOLDOWN
        else:
            state.setdefault('source_paused_until', {})[active['source']] = clock+PROBE_COOLDOWN
    attempts = state.setdefault('branch_refresh_attempts', {})
    attempts[f"{active['source']}:{active['store_id']}"] = clock
    state['branch_refresh_attempts'] = {key: stamp for key, stamp in attempts.items() if clock-stamp < BRANCH_PROBE_COOLDOWN}
    finished = {k: active[k] for k in ('job_id','source','store_id','probe_kind') if k in active}
    checks = [branch for branch in evidence.get('branches') or ()
              if isinstance(branch, dict) and str(branch.get('store_id')) == active['store_id']]
    target_check = checks[0] if len(checks) == 1 else {}
    state['last_branch_refresh'] = {**finished, 'status': match.get('status') or result.get('status'),
                                    'branch_state':target_check.get('state'),
                                    'branch_observed_at':target_check.get('observed_at'),
                                    'price_rows': len(prices), 'unconfirmed_price_rows': unconfirmed_prices,
                                    'reason': match.get('error_code')}
    state['branch_refresh_at'] = clock
    state.pop('active_branch_refresh')
    state['status'] = 'branch_refresh_checked'


def refresh_due_wishlist_prices(runtime, client, state):
    active = state.get('active_wishlist_price_refresh')
    if not active:
        active = {'attempt_key':'wishlist-due-prices-'+uuid.uuid4().hex}
        state['active_wishlist_price_refresh'] = active
        state['status'] = 'wishlist_price_refresh_running'
        save_status(runtime,state)
    if job_id := active.get('job_id'):
        first = get(client,WISHLIST_PRICE_JOBS+job_id)
    else:
        reply = client.post('/api/wishlist/refresh-due-prices',headers={'Idempotency-Key':active['attempt_key']})
        first = {'status':'unsupported'} if reply.status_code==404 else reply.raise_for_status().json()
        if job_id := first.get('job_id'):
            active['job_id'] = job_id
            save_status(runtime,state)
    result = wait_job(client,first,WISHLIST_PRICE_JOBS,60)
    clock = time.time()
    status = result.get('stop_reason') or result['status']
    interval = {'busy':INTERVAL_SECONDS,'unsupported':FRESH_ACCESS_PROBE_INTERVAL,
                'process_interrupted':INTERVAL_SECONDS}.get(status,WISHLIST_PRICE_INTERVAL)
    checked = result.get('check_summary') or {}
    state['last_wishlist_price_refresh'] = {'finished_at':clock,'job_id':active.get('job_id'),'status':status,
                                            **{key:checked[key] for key in ('selected_at_start','read','unverified','price_read','availability_read')
                                               if key in checked}}
    # Retailer pauses are enforced per network and branch by the API.
    state['wishlist_price_next_at'] = clock+interval
    state.pop('active_wishlist_price_refresh')
    state['status'] = 'wishlist_price_refresh_checked'
    save_status(runtime,state)


def tick(runtime):
    runtime.mkdir(exist_ok=True, mode=0o700)
    with (runtime / 'background-maintenance.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state = read_status(runtime)
        state.update(last_tick_at=time.time(), interval_seconds=INTERVAL_SECONDS)
        state.pop('error', None)
        state.pop('startup_error_code', None)
        ledger = Ledger(runtime)
        try:
            sample_job_storage(runtime, state, state['last_tick_at'])
            ledger.sync_wishlist_events()
            ensure_server()
            with watch_lock(runtime) as acquired:
                if not acquired:
                    state['status'] = 'daily_check_running'
                    return
                if (not state.get('active_wishlist_price_refresh') and
                        scheduled_run_due(ledger.last_daily_run(), datetime.now(timezone.utc), grace_minutes=15)):
                    state['status'] = 'daily_catchup_running'
                    save_status(runtime, state)
                    run(runtime, scheduled=True)
                    state['last_daily_catchup'] = ledger.last_daily_run()['run_id']
                    state['status'] = 'daily_catchup_finished'
                    return
            with httpx.Client(base_url='http://127.0.0.1:8847', timeout=12, trust_env=False) as client:
                queue = CatalogQueue(runtime)
                queue.project_depth()
                queue.project_observations()
                if not state.get('active_job') and (batches := queue.batches(pending='events')):
                    publish_catalog_batches(queue, batches, ledger, get(client, '/api/wishlist?monitor=true&include_items=false'))
                probe = state.get('fresh_access_probe') or {}
                refresh_due = (state.get('last_batch') and
                               time.time()-state.get('branch_refresh_at', 0) >= BRANCH_REFRESH_INTERVAL)
                fresh_due = (state.get('last_batch') and
                             time.time()-probe.get('finished_at', 0) >= FRESH_ACCESS_PROBE_INTERVAL)
                clock = time.time()
                magnit_ready = max(queue.source_retry_after('magnit'),state.get('source_paused_until',{}).get('magnit',0)) <= clock
                magnit_due = magnit_ready and clock-state.get('last_magnit_scan_at',0) >= MAGNIT_SCAN_INTERVAL
                magnit_tree_due = magnit_ready and clock >= state.get('magnit_tree_next_at',0)
                wishlist_price_due = clock >= state.get('wishlist_price_next_at',0)
                magnit_active = state.get('active_magnit_tree') or state.get('active_magnit_scan')
                can_probe = (not (state.get('active_job') or state.get('pending_start') or magnit_active)
                             and (refresh_due or fresh_due or magnit_due or magnit_tree_due or wishlist_price_due)
                             and not any(get(client, '/api/background-status')['running_jobs'].values()))
                if state.get('active_magnit_tree'):
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            scan_magnit_tree_tick(runtime,client,state)
                elif state.get('active_magnit_scan'):
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            scan_magnit_tick(runtime,client,state,ledger)
                elif state.get('active_branch_refresh'):
                    refresh_branch(runtime, client, state, ledger)
                elif probe.get('job_id') or probe.get('request'):
                    state['status'] = 'fresh_access_probe'
                    poll_fresh_access(runtime, client, state)
                elif state.get('active_wishlist_price_refresh') or (can_probe and wishlist_price_due):
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            refresh_due_wishlist_prices(runtime,client,state)
                elif can_probe and refresh_due and not fresh_due:
                    refresh_branch(runtime,client,state,ledger)
                elif can_probe and fresh_due:
                    state['status'] = 'fresh_access_probe'
                    poll_fresh_access(runtime, client, state)
                elif can_probe and magnit_due:
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            scan_magnit_tick(runtime,client,state,ledger)
                elif can_probe and magnit_tree_due:
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            scan_magnit_tree_tick(runtime,client,state)
                else:
                    catalog_tick(runtime, client, state, ledger)
        except (CatalogStartupError, OSError, httpx.HTTPError, TimeoutError, ValueError, RuntimeError) as error:
            state.update(status='retry_next_tick',error=type(error).__name__)
            if isinstance(error, CatalogStartupError):
                state['startup_error_code'] = error.code
            raise
        finally:
            save_status(runtime, state)


if __name__ == '__main__':
    tick(ROOT / '.runtime')
