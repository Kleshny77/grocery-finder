"""Read documented, store-scoped category feeds without a text query."""

import asyncio
from collections import defaultdict
from hashlib import sha256
import json
import time

import httpx

from .budget import BudgetExceeded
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


def category_id(state):
    if state.get('source') == 'lenta' and state.get('scope') == SCOPE:
        return state['lenta_category']['category_id']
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


async def store_menu(reader, store):
    payload = await reader.t.json(BASE+'/catalog/v1/categories', params=catalog_params(store))
    return published_menu(payload)


def selection(menu, cid):
    if cid not in menu:
        raise ValueError('lenta_category_not_in_menu')
    parents = []
    current = menu[cid]
    while (parent := current['parent_id']):
        parents.append(parent)
        current = menu[parent]
    children = defaultdict(list)
    for entry in menu.values():
        children[entry['parent_id']].append(entry['category_id'])
    descendants = [cid]
    for child in descendants:
        descendants.extend(children[child])
    return menu[cid] | {'parent_ids': list(reversed(parents))}, set(parents + descendants)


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


async def read_window(reader, store, state, menu=None):
    category, allowed = selection(menu if menu is not None else await store_menu(reader, store), category_id(state))
    if category != state['lenta_category']:
        return SourceResult(source='lenta', status='error', error_code='lenta_category_changed')
    offset, limit = state['next_offset'], state['limit']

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
    return SourceResult(source='lenta', status='partial', stores=[store], offers=prices,
                        catalog_price_evidence=prices, truncated=cursor['next_offset'] is not None,
                        observed_at=stamp, browser_evidence={'pagination':[cursor], 'lenta_variant_anchors':anchors})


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
                directory = await reader.directory()
                groups = [group for group in directory_groups(directory, req)
                          if any(directory_address_matches(row, req.location.address) for row in group)]
                if len(groups) != 1:
                    return {'status':'lenta_store_not_verified'}
                store, store_format = await reader.resolve_group(groups[0], req)
                if store is None or store.id != plan.store_id:
                    return {'status':'lenta_store_not_verified'}
                menu = await store_menu(reader, store)
                base = {'source': 'lenta', 'sales_channel': PICKUP_CHANNEL,
                        'store_id':store.id, 'store_format':store_format, 'menu_observed_at':now(),
                        'menu_sections':len(menu), 'full_assortment_verified':False}
                if plan.category_id is None:
                    return base | {'status':'lenta_menu_observed', 'categories':list(menu.values())}
                category, _ = selection(menu, plan.category_id)
                state = {'source':'lenta', 'sales_channel':PICKUP_CHANNEL, 'scope':SCOPE,
                         'store':store.model_dump(), 'query':req.query, 'next_offset':0,
                         'limit':PAGE_SIZE, 'lenta_category':category}
                previous = queue.current(req, state)
                if previous and previous['state'].get('lenta_category') == category:
                    same_address = directory_address_matches({'address':previous['state']['store']['address']},store.address)
                    completed_recently = time.time() - previous['last_attempt'] < 86400
                    if same_address and (previous['status'] != 'complete' or completed_recently):
                        return base | {'status':'lenta_category_already_registered', 'queue_id':previous['id'],
                                       'next_position':previous['state']['next_offset']}
                result = await read_window(reader, store, state, menu)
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
