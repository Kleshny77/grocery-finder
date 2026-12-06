"""Drain saved catalog cursors and recover a missed daily check on this Mac."""
from __future__ import annotations

import fcntl
import json
from math import isfinite
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .catalog_progress import observation_day, queue_priority
from .catalog_queue import CatalogQueue, CURSOR_FAILURE_COOLDOWN, can_retry_prices, scheduled_at
from .coverage import branch_groups
from .coverage_journal import load_journal
from .deal_watch import (Ledger, ROOT, advance_promotion, promotion_request, run,
                         scheduled_run_due, wait_job, watch_lock)
from .normalize import distance
from .offer_state import price_refresh_due_at, timestamp
from .preferences import EXCLUDED_SALES_CHANNELS, source_policy
from .coverage_scope import direct_price_sample, price_scope
from .proxy import CatalogStartupError, ensure_server
from .ranking import normalized_address
from .zones import location_for

INTERVAL_SECONDS = 180
PROBE_COOLDOWN = 45 * 60
JOB_FAILURE_COOLDOWN = CURSOR_FAILURE_COOLDOWN
PRICE_RETRY_INTERVAL = 4
FRESH_ACCESS_PROBE_INTERVAL = 6 * 3600
BRANCH_REFRESH_INTERVAL = 15 * 60
BRANCH_PROBE_COOLDOWN = 6 * 3600
MAGNIT_SCAN_INTERVAL = 15 * 60
WISHLIST_PRICE_INTERVAL = 15 * 60
RETAILER_BLOCKS = {'access_check', 'captcha', 'http_forbidden', 'rate_limited', 'network_blocked', 'needs_login',
                   'disabled', 'cooldown', 'catalog_layout_unverified', 'needs_setup'}
JOBS = '/api/catalog-queue/jobs/'
SEARCH_JOBS = '/api/search-jobs/'
WISHLIST_PRICE_JOBS = '/api/wishlist/jobs/'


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
                  branch_cooldowns=None, source_last_attempts=None):
    def priority(row):
        store = row['state'].get('store') or {}
        branch = observations.get(f"{row['source']}:{store.get('id')}", {})
        sample = direct_price_sample(branch, now=now) or branch.get('last_price_example') or {}
        deadline = price_refresh_due_at(sample)
        stale = deadline is None or deadline <= now
        return (-(source_last_attempts or {}).get(row['source'], 0),
                queue_priority(row) + (4 if store and stale else 0))

    state={'source_paused_until':cooldowns,'cursor_paused_until':cursor_cooldowns or {},
           'branch_paused_until':branch_cooldowns or {}}
    ready = (row for row in rows if (due:=scheduled_at(row,state)) is not None and due<=now)
    return max(ready, key=priority, default=None)


def select_price_retry(rows, source_cooldowns, cursor_cooldowns, *, now, branch_cooldowns=None):
    state={'source_paused_until':source_cooldowns,'cursor_paused_until':cursor_cooldowns,
           'branch_paused_until':branch_cooldowns or {}}
    eligible = [row for row in rows if (due:=scheduled_at(row,state,retry_prices=True)) is not None and due<=now]
    return min(eligible, key=lambda row: (row.get('price_retry', {}).get('checked_at', 0),
                                          row['last_attempt']), default=None)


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


def branch_refresh_sample(branch, *, now):
    if not str(branch.get('store_id') or '').startswith(('osm:', 'edadeal:')):
        sample = direct_price_sample(branch, now=now)
        if sample and (deadline := price_refresh_due_at(sample)) is not None and deadline <= now:
            return sample, True
    return branch.get('last_price_example') or {}, False


def latest_branch_attempt_by_source(attempts):
    latest = {}
    for key, stamp in attempts.items():
        source, separator, _ = key.partition(':')
        if separator:
            latest[source] = max(latest.get(source, 0), stamp)
    return latest


def oldest_branch(observations, attempted, paused_sources, *, now, prefer_direct=None):
    home = location_for()
    latest_attempt = latest_branch_attempt_by_source(attempted)
    candidates = []
    for key, observed in observations.items():
        source = observed['source']
        store = observed.get('store') or {}
        sample, direct = branch_refresh_sample(observed, now=now)
        lat, lon = store.get('latitude'), store.get('longitude')
        if (not sample.get('observed_at') or not sample.get('name') or not store.get('address')
                or not observed.get('store_id')
                or lat is None or lon is None or source in paused_sources
                or source == 'dobryninsky' or not source_policy(source)['scheduled_discovery']
                or distance(home.latitude, home.longitude, lat, lon) > home.radius_m
                or now-attempted.get(key, 0) < BRANCH_PROBE_COOLDOWN):
            continue
        deadline = price_refresh_due_at(sample)
        if deadline is not None and deadline <= now:
            alternate_scope = prefer_direct is not None and direct != prefer_direct
            candidates.append((alternate_scope, latest_attempt.get(source, 0), deadline, key, observed))
    return min(candidates, default=(None, None, None, None, None))[4]


def unpriced_branch(coverage, state, *, now):
    """Probe a known retailer ID without a comparable direct price."""
    closed = {(row['source'], str(row['store_id']))
              for row in coverage['mandatory_progress']['closed_exclusions']}
    attempted = state.get('branch_refresh_attempts') or {}
    latest_attempt = latest_branch_attempt_by_source(attempted)
    candidates = []
    for (source, store_id), group in branch_groups(coverage['stores']).items():
        if (source, store_id) in closed or any(direct_price_sample(item,now=now) for item in group):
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
        probe = {'source': source, 'store_id': store_id, 'store': row, 'probe_kind': 'first_address_price'}
        candidates.append((latest_attempt.get(source, 0), last, key, probe))
    return min(candidates, default=(None, None, None, None))[3]


def finish_catalog_job(runtime, client, state, ledger):
    active = state['active_job']
    first = get(client, JOBS + active['job_id'])
    result = wait_job(client, first, JOBS, 65)
    page = result.get('continuation') or {}
    reason = (page.get('stop_reason') or result.get('stop_reason')
              or result.get('error_code') or result.get('status') or 'page_saved')
    scope = page.get('failure_scope') or result.get('failure_scope')
    if reason in RETAILER_BLOCKS and scope != 'branch':
        state['source_paused_until'][active['source']] = time.time() + PROBE_COOLDOWN
    elif scope == 'branch' or result.get('status') in {'failed', 'stopped', 'not_found'}:
        state.setdefault('cursor_paused_until', {})[active['queue_id']] = time.time() + JOB_FAILURE_COOLDOWN
        if scope == 'branch' and active.get('store_id') and reason in RETAILER_BLOCKS:
            state.setdefault('branch_paused_until', {})[branch_key(active)] = time.time() + JOB_FAILURE_COOLDOWN
    discoveries = []
    price_rows = 0
    journal_status = 'no_pages'
    queue = CatalogQueue(runtime)
    batches = queue.batches(job_id=active['job_id'])
    if batches:
        price_rows = sum(len(batch['offers']) for batch in batches)
        if any(not batch['events_done'] for batch in batches):
            discoveries = publish_catalog_batches(queue, batches, ledger, get(client, '/api/wishlist?monitor=true&include_items=false'))
        journal_status = 'recorded'
    elif (page.get('pages_read') or result.get('confirmed')) and (search_id := result.get('search_id')):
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
    if active.get('retry_prices'):
        state['last_batch']['price_retry'] = {key: result.get(key, 0) for key in ('checked', 'confirmed', 'remaining')}
    state['recent_batches'] = [*state.get('recent_batches', [])[-47:], state['last_batch']]
    state.pop('active_job')
    state['status'] = 'processed'
    save_status(runtime, state)


def prepare_catalog_attempt(runtime, state):
    rows = CatalogQueue(runtime).rows()
    clock = time.time()
    for key in ('source_paused_until', 'cursor_paused_until', 'branch_paused_until'):
        state[key] = {identity: until for identity, until in state.get(key, {}).items() if until > clock}
    branches = load_journal(runtime / 'coverage-observations.json')['branches']
    row = select_cursor(rows, state['source_paused_until'], branches,
                        now=clock, cursor_cooldowns=state['cursor_paused_until'],
                        branch_cooldowns=state['branch_paused_until'],
                        source_last_attempts=state.get('source_last_attempts'))
    next_batch = state.get('batches_started', 0)+1
    retry = None
    if row is None or next_batch % PRICE_RETRY_INTERVAL == 0:
        retry = select_price_retry(rows, state['source_paused_until'],
                                   state['cursor_paused_until'], now=clock, branch_cooldowns=state['branch_paused_until'])
        row = retry or row
    if not row:
        state['status'] = 'backoff' if any(r['status']!='complete' or can_retry_prices(r) for r in rows) else 'empty'
        return
    return {'attempt_key': uuid.uuid4().hex, 'number': next_batch,
            'request': {'queue_id': row['id'], 'budget_seconds': 60, 'max_requests': 100,
                        'max_pages': 3, 'idle_only': True, 'retry_prices': retry is not None,
                        'expected_last_attempt': row['last_attempt']},
            'source': row['source'], 'store_id': (row['state'].get('store') or {}).get('id'),
            'created_at': clock}


def catalog_tick(runtime, client, state, ledger):
    if state.get('active_job'):
        return finish_catalog_job(runtime, client, state, ledger)
    attempt = state.get('pending_start')
    if not attempt:
        attempt = prepare_catalog_attempt(runtime, state)
        if not attempt:
            return
        state['pending_start'] = attempt
        state['status'] = 'starting'
        save_status(runtime, state)
    response = client.post('/api/catalog-queue/continue', json=attempt['request'],
                           headers={'Idempotency-Key': attempt['attempt_key']})
    if response.status_code in {409, 422}:
        state.pop('pending_start', None)
        state.setdefault('cursor_paused_until', {})[attempt['request']['queue_id']] = time.time() + JOB_FAILURE_COOLDOWN
        state.update(status='start_rejected', error=f'HTTP {response.status_code}')
        save_status(runtime, state)
        return
    start = response.raise_for_status().json()
    if not start.get('job_id'):
        state.pop('pending_start', None)
        state['status'] = start.get('status', 'no_job_started')
        return
    state['active_job'] = {'job_id': start['job_id'], 'queue_id': attempt['request']['queue_id'],
                           'source': attempt['source'], 'store_id': attempt['store_id'],
                           'retry_prices': attempt['request']['retry_prices'],
                           'started_at': attempt['created_at']}
    state.pop('pending_start', None)
    state['status'] = 'running'
    state['batches_started'] = attempt['number']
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


def scan_magnit_tick(runtime, client, state, ledger):
    prefix = '/api/promotion-scan-jobs/'
    active = state.get('active_magnit_scan')
    if not active:
        request = promotion_request(ledger,'magnit')
        request.update(max_stores=1,max_pages=min(request['max_pages'],8),budget_seconds=60,max_requests=36)
        active = {'attempt_key':'magnit-catalog-'+uuid.uuid4().hex,'request':request}
        state['active_magnit_scan'] = active
        save_status(runtime,state)
    if job_id := active.get('job_id'):
        start = get(client,prefix+job_id)
    else:
        start = client.post(prefix+'start',json=active['request'],
            headers={'Idempotency-Key':active['attempt_key']}).raise_for_status().json()
        if job_id := start.get('job_id'):
            active['job_id'] = job_id
            state['status'] = 'magnit_catalog_running'
            save_status(runtime,state)
    result = wait_job(client,start,prefix,75)
    events = []
    if result.get('status')=='complete':
        if prices := list(home_prices(result.get('offers',[]))):
            events = ledger.compare(prices,get(client,'/api/wishlist?monitor=true&include_items=false'),check_wishes=False)['new_deals']
        advance_promotion(ledger,active['request'],result)
    state['last_magnit_scan_at'] = time.time()
    state['last_magnit_scan'] = {'job_id':job_id,'status':result.get('status'),'stop_reason':result.get('stop_reason'),
        'priced_promotions':result.get('payable_offers',0),'new_deal_event_ids':[x['event_id'] for x in events],
        'branches':[{k:b.get(k) for k in ('store_id','address','scan')} for b in result.get('branches',[])]}
    state.pop('active_magnit_scan')
    state['status'] = 'magnit_catalog_checked'


def branch_price_observations(client, result):
    if isinstance(saved := result.get('branch_price_observations'), list):
        return saved
    if search_id := result.get('search_id'):
        try:
            return get(client, f'/api/search/{search_id}/catalog-prices')['offers']
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            return None
    return []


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
        unpriced = unpriced_branch(coverage, state, now=now)
        prefer_direct = state.get('last_stale_price_scope') != 'direct_branch'
        stale = oldest_branch(branches, attempted, paused, now=now, prefer_direct=prefer_direct)
        last_kind = (state.get('last_branch_refresh') or {}).get('probe_kind')
        row = (unpriced or stale) if last_kind == 'stale_price' else (stale or unpriced)
        if not row:
            state['branch_refresh_at'] = now
            return
        store = row['store']
        source = row['source']
        sample, direct = branch_refresh_sample(row, now=now)
        if row.get('probe_kind') == 'first_address_price':
            sample, direct = {}, True
        request = {
            'sources': [source], 'query': sample['name'][:150] if sample else 'хлеб',
            'location': {'latitude': store['latitude'], 'longitude': store['longitude'],
                         'address': store['address'], 'radius_m': 100},
            'catalog_only': True, 'refresh': True, 'verified_only': True, 'allow_loyalty': True,
            'per_source_limit': 10, 'budget_seconds': 65, 'max_requests': 45,
        }
        if source == 'pyaterochka' and len(str(store['id'])) == 4 and str(store['id']).isalnum():
            request['pyaterochka_store'] = str(store['id'])
        if direct:
            request['branch_price_only'] = True
        if direct and source == 'dixy' and str(store['id']).isascii() and str(store['id']).isdecimal():
            request['dixy_store_id'] = str(store['id'])
        active = {'request':request,'attempt_key':'branch-probe-'+uuid.uuid4().hex,'started_at':now,
                  'source':source,'store_id':str(row['store_id']),'probe_kind':row.get('probe_kind','stale_price')}
        if sample and sample.get('sales_channel'):
            active['sales_channel'] = sample['sales_channel']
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
    offers = branch_price_observations(client,result)
    checked_at = time.time()
    request = active.get('request') or {}
    direct = request.get('branch_price_only') is True
    expected = request.get('location') or {}
    for offer in offers or []:
        store = offer.get('store') or {}
        if (offer['source'] != active['source'] or store.get('id') != active['store_id']
                or direct and offer.get('fulfillment') != 'pickup'
                or not offer.get('store_context_verified') or offer.get('price_is_reference_only')
                or offer.get('price_audience') == 'personal'):
            continue
        if direct and (not (address := normalized_address(expected.get('address')))
                or normalized_address(store.get('address')) != address
                or None in (store.get('latitude'), store.get('longitude'),
                            expected.get('latitude'), expected.get('longitude'))
                or distance(store['latitude'], store['longitude'], expected['latitude'], expected['longitude']) > 30):
            unconfirmed_prices += 1
            continue
        channel = offer.get('sales_channel')
        price = offer.get('price_rub')
        observed_at = timestamp(offer.get('observed_at'))
        deadline = price_refresh_due_at(offer)
        if ((active.get('sales_channel') and channel != active['sales_channel'])
                or channel in EXCLUDED_SALES_CHANNELS or offer.get('cache_hit')
                or direct and price_scope(active['source'], channel, offer.get('price_context_method')) != 'branch_catalog'
                or type(price) not in {int,float} or not isfinite(price) or price <= 0
                or observed_at is None or not active.get('started_at', 0) <= observed_at <= checked_at
                or deadline is None or deadline <= checked_at):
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
    if active.get('probe_kind') == 'stale_price':
        state['last_stale_price_scope'] = 'direct_branch' if direct else 'existing_channel'
    branch_checks = [row for row in (evidence.get('branches') or ())
                     if isinstance(row,dict) and str(row.get('store_id')) == active['store_id']]
    branch_check = branch_checks[0] if len(branch_checks) == 1 else {}
    state['last_branch_refresh'] = {**finished, 'status': match.get('status') or result.get('status'),
                                    'query': request.get('query'), 'branch_state': branch_check.get('state'),
                                    'branch_observed_at': branch_check.get('observed_at'),
                                    'price_rows': len(prices), 'direct_price_rows': len(prices) if direct else 0,
                                    'unconfirmed_price_rows': unconfirmed_prices,
                                    'reason': match.get('error_code') or ('catalog_snapshot_expired' if offers is None else None)}
    state['branch_refresh_at'] = clock
    state.pop('active_branch_refresh')
    state['status'] = 'branch_refresh_checked'


def refresh_due_wishlist_prices(runtime, client, state):
    active = state.get('active_wishlist_price_refresh')
    if not active:
        active = {'attempt_key': 'wishlist-due-prices-' + uuid.uuid4().hex}
        state['active_wishlist_price_refresh'] = active
        state['status'] = 'wishlist_price_refresh_running'
        save_status(runtime, state)
    if job_id := active.get('job_id'):
        first = get(client, WISHLIST_PRICE_JOBS + job_id)
    else:
        response = client.post('/api/wishlist/refresh-due-prices', headers={'Idempotency-Key': active['attempt_key']})
        first = {'status': 'unsupported'} if response.status_code == 404 else response.raise_for_status().json()
        if job_id := first.get('job_id'):
            active['job_id'] = job_id
            save_status(runtime, state)
    result = wait_job(client, first, WISHLIST_PRICE_JOBS, 60)
    clock = time.time()
    status = result.get('stop_reason') or result['status']
    interval = {'busy': INTERVAL_SECONDS, 'not_found': INTERVAL_SECONDS,
                'process_interrupted': INTERVAL_SECONDS, 'unsupported': FRESH_ACCESS_PROBE_INTERVAL
                }.get(status, WISHLIST_PRICE_INTERVAL)
    checked = result.get('check_summary') or {}
    state['last_wishlist_price_refresh'] = {
        'finished_at': clock, 'job_id': job_id, 'status': status,
        **{key: checked[key] for key in ('selected_at_start','read','unverified','price_read','availability_read')
           if key in checked},
    }
    paused = result.get('paused_sources')
    retry_after = (result.get('retry_after') or 0) if paused is None or len(paused) > 1 else 0
    state['wishlist_price_next_at'] = max(clock + interval, retry_after)
    state.pop('active_wishlist_price_refresh')
    state['status'] = 'wishlist_price_refresh_checked'
    save_status(runtime, state)


def tick(runtime):
    from .publisher_backoff import publisher_retry_after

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
            for source in ('magnit', 'lenta'):
                if (pause := publisher_retry_after(runtime, source)) > time.time():
                    paused_sources = state.setdefault('source_paused_until', {})
                    paused_sources[source] = max(paused_sources.get(source, 0), pause)
            with watch_lock(runtime) as acquired:
                if not acquired:
                    state['status'] = 'daily_check_running'
                    return
                if (not state.get('active_wishlist_price_refresh')
                        and scheduled_run_due(ledger.last_daily_run(), datetime.now(timezone.utc), grace_minutes=15)):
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
                magnit_due = (clock >= state.get('source_paused_until', {}).get('magnit', 0)
                              and clock-state.get('last_magnit_scan_at', 0) >= MAGNIT_SCAN_INTERVAL)
                wishlist_price_due = clock >= state.get('wishlist_price_next_at', 0)
                can_probe = (not (state.get('active_job') or state.get('pending_start'))
                             and (refresh_due or fresh_due or magnit_due or wishlist_price_due)
                             and not any(get(client, '/api/background-status')['running_jobs'].values()))
                if state.get('active_branch_refresh'):
                    refresh_branch(runtime, client, state, ledger)
                elif probe.get('job_id') or probe.get('request'):
                    state['status'] = 'fresh_access_probe'
                    poll_fresh_access(runtime, client, state)
                elif state.get('active_magnit_scan'):
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            scan_magnit_tick(runtime,client,state,ledger)
                elif state.get('active_wishlist_price_refresh'):
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            refresh_due_wishlist_prices(runtime,client,state)
                elif can_probe and refresh_due and not fresh_due:
                    refresh_branch(runtime,client,state,ledger)
                elif can_probe and fresh_due:
                    state['status'] = 'fresh_access_probe'
                    poll_fresh_access(runtime,client,state)
                elif can_probe and magnit_due:
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            scan_magnit_tick(runtime,client,state,ledger)
                elif can_probe and wishlist_price_due:
                    with watch_lock(runtime) as acquired:
                        if acquired:
                            refresh_due_wishlist_prices(runtime,client,state)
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
