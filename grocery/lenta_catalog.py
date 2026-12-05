"""Read documented, store-scoped category feeds without a text query."""

import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import time
from uuid import uuid4

import httpx

from .budget import BudgetExceeded
from .coverage_signals import stamp as observed_time
from .deep_catalog import branch_matches, encoded
from .lenta import (ACCESS_STOPS, BASE, PICKUP_CHANNEL, Lenta, addressed_prices, catalog_params,
                    directory_address_matches, directory_groups, is_weighted, page_error, product_images)
from .models import SearchRequest, SourceResult, now
from .normalize import amount_from_name, assorted_product, clean


SCOPE = 'published_product_category'
PAGE_SIZE = 40
# The unfiltered API advertises 1000 for both formats. Treat this boundary
# as unverified coverage and prefer a smaller published category.
UNVERIFIED_WINDOW_SIZE = 1000
PRICE_CONTEXT = 'lenta_category_store_readback'
SCHEDULED_PAGE_REQUESTS = 6
MAX_BATCH_CATEGORIES = 3
SECTION_MAX_AGE = 24 * 3600
UNREADABLE_CATEGORY_STOPS = {'lenta_category_not_in_menu','lenta_category_changed','lenta_category_window_unverified'}


def category_id(state):
    if state.get('source') == 'lenta' and state.get('scope') == SCOPE:
        return state['lenta_category']['category_id']
    return None


def unopened_section(row):
    state = row['state']
    return (category_id(state) is not None and state.get('sales_channel')==PICKUP_CHANNEL
            and row['status']=='pending' and row['pages_read']==0 and state.get('next_offset')==0
            and not state.get('product_ids'))


def same_section(first, second):
    observations = {'head_verified','menu_sha256'}
    return ({key:value for key,value in first.items() if key not in observations}
            == {key:value for key,value in second.items() if key not in observations})


def refresh_context(runtime, state):
    from .catalog_progress import CatalogProgress

    store = state['store']
    current = CatalogProgress(runtime).saved_pass('lenta',store['id'],PICKUP_CHANNEL,state['query'],str(category_id(state)))
    if (current and current['complete'] and branch_matches(current['store'],store)
            and current.get('published_category',{}).get('category_id')==category_id(state)):
        return {'generation':uuid4().hex,'from_started_at':current['started_at']}
    return None


def category_error(error):
    code = str(error)
    return (code if code.startswith('lenta_') or code in
            {'pagination_unverified', 'context_unverified', 'sku_missing', 'overlapping_pages'}
            else 'lenta_catalog_unverified')


def http_failure(error):
    from .globus_catalog import category_http_error

    details = category_http_error(error)
    if details['error_code'] == 'globus_source_unavailable':
        details['error_code'] = 'lenta_catalog_unavailable'
    details['error_code'] = ACCESS_STOPS.get(error.response.status_code,details['error_code'])
    return details


def record_access_failure(queue, error):
    from .catalog_queue import CURSOR_FAILURE_COOLDOWN

    failure = http_failure(error)
    if failure['error_code'] in ACCESS_STOPS.values():
        retry_after = max(time.time() + CURSOR_FAILURE_COOLDOWN, failure.get('retry_after', 0))
        if queue is not None:
            queue.pause_source('lenta', retry_after)
        failure['retry_after'] = retry_after
    return failure


def published_menu(payload):
    rows = payload.get('categories') if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError('lenta_menu_unverified')
    entries = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('lenta_menu_unverified')
        cid, parent, level = row.get('id'), row.get('parentId'), row.get('level')
        if (type(cid) is not int or cid <= 0 or cid in entries or type(parent) is not int or parent < 0
                or type(level) is not int or level < 1 or not isinstance(row.get('name'), str) or not clean(row['name'])):
            raise ValueError('lenta_menu_unverified')
        entries[cid] = {'category_id': cid, 'title': clean(row['name']), 'parent_id': parent, 'level': level}
    for entry in entries.values():
        parent = entries.get(entry['parent_id'])
        expected_level = 1 if entry['parent_id'] == 0 else parent['level'] + 1 if parent else None
        if expected_level != entry['level']:
            raise ValueError('lenta_menu_unverified')
    return entries


async def store_menu(reader, store, store_format):
    payload = await reader.t.json(BASE+'/catalog/v1/categories', params=catalog_params(store))
    entries = published_menu(payload)
    categories = [entries[cid] for cid in sorted(entries)]
    digest = sha256(encoded(categories).encode()).hexdigest()
    observed_at = now()
    data = {'store':store.model_dump(), 'store_format':store_format, 'categories':categories,
            'menu_sha256':digest, 'observed_at':observed_at}
    with closing(sqlite3.connect(reader.t.runtime/'catalog-queue.sqlite3')) as db, db:
        db.execute('''INSERT INTO lenta_menus(store_id,data,observed) VALUES(?,?,?)
            ON CONFLICT(store_id) DO UPDATE SET data=excluded.data,observed=excluded.observed
            WHERE excluded.observed>lenta_menus.observed''',
            (store.id, encoded(data), observed_time(observed_at).timestamp()))
    return entries, digest, observed_at


def category_path(menu, cid):
    parents = []
    current = menu[cid]
    while (parent := current['parent_id']):
        parents.append(parent)
        current = menu[parent]
    return menu[cid] | {'parent_ids':list(reversed(parents))}


def selection(menu, cid):
    if cid not in menu:
        raise ValueError('lenta_category_not_in_menu')
    category = category_path(menu,cid)
    children = defaultdict(list)
    for entry in menu.values():
        children[entry['parent_id']].append(entry['category_id'])
    descendants = [cid]
    for child in descendants:
        descendants.extend(children[child])
    return category, set(category['parent_ids'] + descendants)


def category_read_evidence(state):
    result = state['lenta_category'] | {'head_verified':state.get('lenta_head_verified') is True}
    if digest := state.get('lenta_menu_sha256'):
        result['menu_sha256'] = digest
    return result


def category_cursor(store, category, query):
    return {'source':'lenta', 'sales_channel':PICKUP_CHANNEL, 'scope':SCOPE,
            'store':store, 'query':query, 'next_offset':0,
            'limit':PAGE_SIZE, 'lenta_category':category}


def next_unread_category(menus, rows, paused_branches, clock):
    """Use a saved menu to select work. The reader rechecks it before page one."""
    work = defaultdict(dict)
    for row in rows:
        state = row['state']
        if (cid := category_id(state)) is not None:
            work[state['store']['id']][cid] = row
    options = []
    for menu in menus:
        store = menu['store']
        store_id = store['id']
        if paused_branches.get(f'lenta:{store_id}',0)>clock:
            continue
        entries = {item['category_id']:item for item in menu['categories']}
        parents = {item['parent_id'] for item in entries.values()}
        history = work[store_id]
        observed = observed_time(menu.get('observed_at'))
        reopened = {cid for cid,row in history.items() if cid in entries
                    and observed and category_changed_in_menu(row,store,category_path(entries,cid),
                                                              menu['menu_sha256'],observed.timestamp(),clock)}
        unread = min((entries.keys()-history.keys())|reopened,
                     key=lambda cid:(cid not in reopened,cid in parents,cid),default=None)
        if unread is not None:
            previous = history.get(unread)
            options.append((max((row['last_attempt'] for row in history.values()),default=0),store_id,
                            menu,category_path(entries,unread),previous))
    if not options:
        return None
    _, _, menu, category, previous = min(options, key=lambda item:item[:2])
    return menu, category, previous


def category_changed_in_menu(row, store, category, digest, stamp, clock):
    state = row['state']
    error = row.get('last_error')
    if not branch_matches(state['store'],store):
        return False
    if error=='lenta_category_not_in_menu':
        return stamp>row['last_attempt']
    if error!='lenta_category_changed' and row.get('retry_after',0)>clock:
        return False
    return (stamp>=(state.get('read_at') or row['last_attempt']) and digest!=state.get('lenta_menu_sha256')
            and state['lenta_category']!=category)


def menu_progress(queue_path, store_id, passes, clock):
    with closing(sqlite3.connect(queue_path)) as db:
        saved = db.execute('SELECT data,observed FROM lenta_menus WHERE store_id=?',(store_id,)).fetchone()
    if not saved:
        return None
    menu = json.loads(saved[0])
    entries = {item['category_id']:item for item in menu.pop('categories')}
    parents = {item['parent_id'] for item in entries.values()}
    menu_fresh = 0 <= clock-saved[1] <= 86400
    evidence = {}
    for row in passes:
        if (row['source']!='lenta' or row['channel']!=PICKUP_CHANNEL or row['scope']!=SCOPE
                or not branch_matches(menu['store'],row['store'])):
            continue
        category = row.get('published_category') or {}
        cid = category.get('category_id')
        if (cid not in entries or category_path(entries,cid) !=
                {key:value for key,value in category.items() if key not in {'head_verified','menu_sha256'}}):
            continue
        complete = row['complete'] and category.get('head_verified') is True
        current = menu_fresh and row['fresh'] and category.get('menu_sha256')==menu['menu_sha256']
        status = ('completed_current_menu' if current else 'completed_previous_observation') if complete else 'partial'
        priority = (complete and current, complete, row.get('last_observed_at') or 0)
        if cid not in evidence or priority > evidence[cid][0]:
            evidence[cid] = (priority, {'status':status, 'last_observed_at':row.get('last_observed_at')})
    sections = [item | (evidence[cid][1] if cid in evidence else {'status':'unread'}) for cid,item in entries.items()]
    counts = Counter(item['status'] for item in sections)
    return menu | {'scope':'published_store_navigation','sales_channel':PICKUP_CHANNEL,
                   'menu_fresh':menu_fresh, 'published_sections':len(sections),
                   'published_leaf_sections':sum(cid not in parents for cid in entries),
                   'completed_current_menu':counts['completed_current_menu'],
                   'completed_previous_observation':counts['completed_previous_observation'],
                   'partial_sections':counts['partial'],'unread_sections':counts['unread'],
                   'sections':sections, 'single_retailer_revision_verified':False,
                   'full_assortment_verified':False}


def listing_anchors(items):
    return {str(row['id']): {
        'name': clean(row['name']), 'price_basis': 'kg' if is_weighted(row) else 'package',
        'exact_name': not assorted_product(row['name']) and
                      (is_weighted(row) or amount_from_name(row['name'])[0] is not None),
        'native_category_id': row.get('categoryId'),
    } for row in items if isinstance(row.get('name'),str) and clean(row['name'])}


def window_fingerprint(items, anchors):
    sequence = [[str(row['id']), anchors.get(str(row['id']))] for row in items]
    return sha256(json.dumps(sequence, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


async def read_window(reader, store, state, menu, menu_digest):
    category, allowed = selection(menu, category_id(state))
    if category != state['lenta_category']:
        return SourceResult(source='lenta', status='error', error_code='lenta_category_changed')
    offset, limit = state['next_offset'], state['limit']
    prior_menu = state.get('lenta_menu_sha256')
    if offset and prior_menu and prior_menu != menu_digest:
        return reader.changed_page(store)

    async def page(position):
        items, total = await reader.read_page(store, None, position, limit, category=category['category_id'])
        if error := page_error(items, store.id, position, limit, total):
            raise ValueError(error)
        if any(type(row.get('categoryId')) is not int or row['categoryId'] not in allowed for row in items):
            raise ValueError('lenta_category_membership_unverified')
        anchors = listing_anchors(items)
        return items, total, anchors, window_fingerprint(items, anchors)

    if offset and reader.verify_boundary:
        _, prior_total, _, prior = await page(state['offset'])
        if prior_total != state['total_index_hits'] or prior != state.get('lenta_boundary'):
            return reader.changed_page(store)
    items, total, anchors, fingerprint = await page(offset)
    if offset and (total != state['total_index_hits'] or set(state.get('seen_ids', ())) & {str(row['id']) for row in items}):
        return reader.changed_page(store)
    if total >= UNVERIFIED_WINDOW_SIZE:
        return SourceResult(source='lenta', status='partial', error_code='lenta_category_window_unverified',
                            stores=[store], browser_evidence={'reported_count':total})
    if total == 0:
        control, control_total = await reader.read_page(store, None, 0, 1)
        if not control or page_error(control,store.id,0,1,control_total):
            raise ValueError('lenta_empty_catalog_unverified')
    head = state.get('lenta_head') if offset else fingerprint
    if offset and offset + len(items) == total:
        _, head_total, _, checked = await page(0)
        if head_total != total or checked != head:
            return reader.changed_page(store)
    stamp = now()
    from .lenta_photos import exact_photo_url

    for row in items:
        sku = str(row['id'])
        if sku in anchors:
            anchors[sku]['observed_at'] = stamp
            if urls := [url for url in product_images(row) if exact_photo_url(sku,url)]:
                anchors[sku]['images'] = list(dict.fromkeys(urls))
    prices = addressed_prices(items, store, stamp, None, offset, limit, category=category['category_id'])
    for offer in prices:
        offer.price_context_method = PRICE_CONTEXT
    cursor = reader.page_state(store, state['query'], items, prices, offset, limit, total) | {
        'scope': SCOPE, 'lenta_category': category, 'lenta_boundary': fingerprint, 'lenta_head': head,
        'lenta_head_verified': offset + len(items) == total,
    }
    # Older cursors can finish their saved observation without claiming a menu
    # fingerprint that was never captured for their first page.
    if not offset or prior_menu:
        cursor['lenta_menu_sha256'] = menu_digest
    if refresh := state.get('lenta_refresh'):
        cursor['lenta_refresh'] = refresh
    return SourceResult(source='lenta', status='partial', stores=[store], offers=prices,
                        catalog_price_evidence=prices, truncated=cursor['next_offset'] is not None,
                        observed_at=stamp, browser_evidence={'pagination':[cursor], 'lenta_variant_anchors':anchors})


async def store_context(reader, req, store_id):
    directory = await reader.directory()
    groups = [group for group in directory_groups(directory, req)
              if any(directory_address_matches(row, req.location.address) for row in group)]
    if len(groups) != 1:
        raise ValueError('lenta_store_not_verified')
    store, store_format = await reader.resolve_group(groups[0], req)
    if store is None or store.id != store_id:
        raise ValueError('lenta_store_not_verified')
    menu, menu_digest, observed_at = await store_menu(reader, store, store_format)
    return store, store_format, menu, menu_digest, observed_at


async def start(engine, plan, budget_seconds):
    from .preferences import sales_scope_allowed

    if not sales_scope_allowed('lenta', PICKUP_CHANNEL):
        return {'status': 'excluded_channel'}
    req = SearchRequest(query=f'раздел {plan.category_id}' if plan.category_id is not None else 'меню Ленты',
                        location=plan.location, sources=['lenta'])
    queue = engine.catalog_queue
    async with engine.search_lock:
        if (pause := queue.source_retry_after('lenta')) > time.time():
            return {'status':'backoff','retry_after':pause}
        reader = Lenta(engine.transport)
        try:
            async with asyncio.timeout(budget_seconds):
                store, store_format, menu, menu_digest, observed_at = await store_context(reader,req,plan.store_id)
                base = {'source': 'lenta', 'sales_channel': PICKUP_CHANNEL,
                        'store_id':store.id, 'store_format':store_format, 'menu_observed_at':observed_at,
                        'menu_sha256':menu_digest,
                        'menu_sections':len(menu), 'full_assortment_verified':False}
                if plan.category_id is None:
                    return base | {'status':'lenta_menu_observed', 'categories':list(menu.values())}
                category, _ = selection(menu, plan.category_id)
                state = category_cursor(store.model_dump(),category,req.query)
                previous = queue.current(req, state)
                if (previous and previous['state'].get('lenta_category') == category
                        and previous['state'].get('lenta_menu_sha256') == menu_digest):
                    same_store = branch_matches(previous['state']['store'],store.model_dump())
                    completed_recently = time.time() - previous['last_attempt'] < 86400
                    if same_store and (previous['status'] != 'complete' or completed_recently):
                        return base | {'status':'lenta_category_already_registered', 'queue_id':previous['id'],
                                       'next_position':previous['state']['next_offset']}
                if refresh := refresh_context(engine.transport.runtime,state):
                    state['lenta_refresh'] = refresh
                result = await read_window(reader, store, state, menu, menu_digest)
                if result.error_code:
                    return base | {'status':result.error_code, **result.browser_evidence}
                cursor, = result.browser_evidence['pagination']
                saved = queue.record(req,cursor,advance=True,offers=result.offers,observation=(req,result))
                return base | {'status':'lenta_category_page_read','queue_id':saved['id'],
                               'next_position':cursor['next_offset'],'unique_products_read':saved['unique_products_read']}
        except BudgetExceeded:
            return {'status':'request_budget'}
        except TimeoutError:
            return {'status':'time_limit'}
        except httpx.HTTPStatusError as error:
            failure = record_access_failure(queue,error)
            reply = {'status':failure['error_code']}
            if 'retry_after' in failure:
                reply['retry_after'] = failure['retry_after']
            return reply
        except httpx.HTTPError:
            return {'status':'lenta_catalog_unavailable'}
        except ValueError as error:
            return {'status':category_error(error)}
