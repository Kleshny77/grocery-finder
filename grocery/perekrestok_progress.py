"""Import addressed category windows into the catalog progress ledger."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time
from urllib.parse import urlsplit
from types import SimpleNamespace

from .catalog_fields import catalog_field_coverage
from .catalog_progress import CatalogProgress, card_observed_time, observation_day
from .models import Location, SearchRequest, Store
from .perekrestok import catalog_failure_evidence
from .perekrestok_catalog import (CATEGORY_PAGE_SIZE, category_label_queue, saved_category_boundary,
                                 saved_category_head)


SOURCE = 'perekrestok'
SCOPE = 'selected_store_category_feed'
MENU_CANDIDATE_SCOPE = 'perekrestok_menu_candidate'
STOCK_EVIDENCE = 'perekrestok_retail_feed_balance_state'


def category_cursor_scope(state):
    if state.get('source') == SOURCE and state.get('scope') == SCOPE:
        category = state['perekrestok_category']
        return SCOPE, category['selected_sap_id'], category['category_id']
    return ()


def refresh_anchor(category):
    """Identify a saved pass for replacement, including pre-generation passes."""
    value = category.get('generation') or category.get('report_fingerprint')
    return value if isinstance(value,str) and re.fullmatch(r'[a-f0-9]{64}',value) else None


def completed_category(runtime, row):
    from .catalog_queue import perekrestok_cursor_eligible
    from .continuation import same_branch

    state = row['state']
    if (row['status'] != 'complete' or state.get('source') != SOURCE or state.get('scope') != SCOPE
            or state.get('sales_channel') != 'direct' or not perekrestok_cursor_eligible(state)):
        return None
    category = state['perekrestok_category']
    if not refresh_anchor(category):
        return None
    store = state['store']
    target = CatalogProgress(runtime).saved_pass(SOURCE, store['id'], 'direct', '',
        (SCOPE, category['selected_sap_id'], category['category_id']))
    if (target is None or not target['end_reached'] or not target['starts_at_zero']
            or target.get('duplicate_or_invalid_ids') or target.get('published_category') != category
            or not same_branch(Store.model_validate(target['store']), Store.model_validate(store))):
        return None
    return target


def menu_candidate_cursor_scope(state):
    if state.get('source')==SOURCE and state.get('scope')==MENU_CANDIDATE_SCOPE:
        category = state['perekrestok_category']
        return SCOPE, category['selected_sap_id'], category['category_id']
    return ()


def category_windows(report, queue, read_at, previous=None):
    if (report.get('request_filter') != {'category':queue['category_id']}
            or report.get('read_method') != 'native_browser'
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',queue['sap_id'])):
        raise ValueError('category_progress_context_unverified')
    start = 1
    boundary_page, prior = None, set()
    if previous:
        boundary_page, _, prior = saved_category_boundary(previous, queue['store_id'], queue['category_id'])
        start = boundary_page + 1
    if (report.get('checked_boundary_page') != boundary_page or report.get('prior_sku_ids', []) != sorted(prior)
            or prior.intersection(queue['observed_skus'])):
        raise ValueError('category_progress_boundary_unverified')
    windows = []
    previous_stamp = 0
    has_next = True
    for number,page in enumerate(report['pages'],start):
        pager = page.get('paginator')
        size = len(page['sku_rows'])
        stamp = card_observed_time(page['observed_at'])
        if (not has_next or type(page.get('page')) is not int or page['page'] != number
                or type(page.get('rows_returned')) is not int or page['rows_returned'] != size
                or not isinstance(pager,dict) or type(pager.get('current')) is not int
                or pager['current'] != number or type(pager.get('nextPageExists')) is not bool
                or pager.get('step',pager.get('perPage',CATEGORY_PAGE_SIZE)) != CATEGORY_PAGE_SIZE
                or (pager['nextPageExists'] and size != CATEGORY_PAGE_SIZE)
                or stamp is None or not previous_stamp <= stamp <= read_at):
            raise ValueError('category_progress_page_unverified')
        windows.append({'page':number,'observed_at':page['observed_at'],'rows':size})
        previous_stamp = stamp
        has_next = pager['nextPageExists']
    if (report.get('end_of_feed_reported') is not (not has_next)
            or type(report.get('unique_skus_returned')) is not int
            or report['unique_skus_returned'] != queue['seed_observed_skus']):
        raise ValueError('category_progress_boundary_unverified')
    return windows, has_next


def category_price(quote, stamp):
    sku = quote['catalog_product_id']
    price = quote.get('price_rub')
    if (type(price) not in (int,float) or not math.isfinite(price) or price <= 0
            or quote.get('observed_at') != stamp or quote.get('price_basis') not in ('package','kg')):
        return None
    url = quote.get('url')
    if not isinstance(url,str):
        return None
    try:
        link = urlsplit(url)
    except ValueError:
        return None
    if (link.scheme != 'https' or link.netloc != 'www.perekrestok.ru'
            or not re.fullmatch(r'/cat/[0-9]+/p/[^/]+-' + sku,link.path)):
        return None
    fields = {'catalog_product_id','name','url','price_rub','price_basis','regular_price_rub',
              'amount','amount_unit','observed_at','price_valid_until','quantity_promotion','weight_promotion'}
    return {key:quote[key] for key in fields if key in quote}


def category_items(report, queue):
    memberships, prices, cards, variants = {}, {}, {}, {}
    for page in report['pages']:
        stamp = page['observed_at']
        for sku in page['sku_rows']:
            if sku is None:
                continue
            categories = page.get('sku_categories')
            published = categories.get(sku,[]) if isinstance(categories,dict) else []
            native = [value for value in published if isinstance(value,str) and value.isdecimal()] if isinstance(published,list) else []
            memberships[sku] = [str(queue['category_id']),*native]
            if title := queue['candidates'].get(sku):
                variants[sku] = {'name':title,'observed_at':stamp}
                if sku in queue['weighted_skus']:
                    variants[sku]['sale_basis'] = 'kg'
        for field,key in (('offers','catalog_product_id'),('product_observations','sku')):
            seen = set()
            for entry in page.get(field,[]):
                sku = entry[key]
                if sku in seen:
                    raise ValueError('category_progress_duplicate_article_evidence')
                seen.add(sku)
                if field=='offers' and sku in queue['price_skus'] and (price := category_price(entry,stamp)):
                    prices[sku] = price
                status = {'confirmed':'in_stock','unavailable':'out_of_stock'}.get(entry.get('availability'))
                if (sku in queue['availability_skus'] and status
                        and entry.get('stock_observed_at') == stamp and entry.get('stock_evidence') == STOCK_EVIDENCE):
                    card = {'published_availability':status,'observed_at':stamp}
                    if cards.setdefault(sku,card) != card:
                        raise ValueError('category_progress_conflicting_stock')
    for sku,(url,stamp) in queue['photo_candidates'].items():
        if sku in variants and stamp == variants[sku]['observed_at']:
            variants[sku]['photo_url'] = url
    return memberships, prices, cards, variants


def previous_category_report(state):
    category = state['perekrestok_category']
    page = category['windows'][-1]['page']
    ordered = state['category_boundary']
    report = {
        'source':SOURCE, 'scope':SCOPE, 'sales_channel':'direct', 'status':'observed',
        'selected_store':state['store'], 'selected_store_verified':True,
        'selected_sap_id':category['selected_sap_id'], 'request_filter':category['request_filter'],
        'checked_boundary_page':page-1 if page>1 else None,
        'prior_sku_ids':sorted(set(state['category_seen_ids'])-set(ordered)),
        'pages':[{'page':page,'sku_rows':ordered,'overlap_with_previous_pages':0,
                  'paginator':{'current':page,'step':CATEGORY_PAGE_SIZE,'nextPageExists':True}}],
    }
    if head := category.get('head'):
        report['category_head'] = head
    if 'category_boundary_variants' in state:
        report['pages'][0]['variant_rows'] = state['category_boundary_variants']
    return report


def category_batch(report, store_id, previous_state=None):
    from .continuation import same_branch

    queue = category_label_queue(report,store_id)
    store = Store.model_validate(report['selected_store'])
    old_category = previous_state['perekrestok_category'] if previous_state else None
    previous = None
    if previous_state:
        if (queue['category_id'] != old_category['category_id'] or queue['sap_id'] != old_category['selected_sap_id']
                or not same_branch(store, Store.model_validate(previous_state['store']))):
            raise ValueError('category_progress_branch_changed')
        if previous_state['next_offset']:
            previous = previous_category_report(previous_state)
    if store.latitude is None or store.longitude is None:
        raise ValueError('category_progress_branch_coordinates_unverified')
    windows, has_next = category_windows(report,queue,time.time(),previous)
    memberships, prices, cards, variants = category_items(report,queue)
    category, sap = queue['category_id'], queue['sap_id']
    offset = previous_state['next_offset'] if previous else 0
    observed_at = card_observed_time(windows[-1]['observed_at'])
    if previous and card_observed_time(windows[0]['observed_at']) <= previous_state['read_at']:
        raise ValueError('category_progress_observation_out_of_order')
    all_windows = old_category['windows'] + windows if previous else windows
    if has_next and any(sku is None for page in report['pages'] for sku in page['sku_rows']):
        raise ValueError('category_progress_boundary_sku_missing')
    head = saved_category_head(report,store_id,category)
    if previous:
        expected_head = saved_category_head(previous,store_id,category)
        if (head is None or expected_head is None
                or any(head.get(key) != expected_head.get(key) for key in ('generation','sku_rows','observed_at','variant_rows'))):
            raise ValueError('category_progress_head_unverified')
    if previous_state and not has_next:
        checked = card_observed_time(head.get('rechecked_at')) if head else None
        if checked is None or not observed_at <= checked <= time.time():
            raise ValueError('category_progress_head_unverified')
    if head and has_next:
        head = {key:value for key,value in head.items() if key != 'rechecked_at'}
    category_info = {
        'category_id':category, 'title':f'Раздел №{category}', 'selected_sap_id':sap,
        'request_filter':{'category':category}, 'page_size':CATEGORY_PAGE_SIZE, 'windows':all_windows,
        'read_started_at':all_windows[0]['observed_at'], 'source_url':report['source_url'],
        'seed_fingerprint':old_category['seed_fingerprint'] if previous else queue['seed_fingerprint'],
    }
    if head:
        category_info.update(head=head,generation=head['generation'])
    fingerprint_inputs = [category_info,memberships,prices,cards,variants]
    if previous:
        fingerprint_inputs.append(old_category['report_fingerprint'])
    fingerprint = hashlib.sha256(json.dumps(fingerprint_inputs,sort_keys=True).encode()).hexdigest()
    category_info['report_fingerprint'] = fingerprint
    seen = queue['observed_skus'] | (set(previous_state['category_seen_ids']) if previous else set())
    next_offset = all_windows[-1]['page'] * CATEGORY_PAGE_SIZE if has_next else None
    branch = store.model_dump(include={'id','name','address','latitude','longitude'})
    state = {'source':SOURCE,'store':branch,'scope':SCOPE,'sales_channel':'direct','query':category_info['title'],
             'perekrestok_category':category_info,'category_seen_ids':sorted(seen),'read_at':observed_at,
             'category_boundary':report['pages'][-1]['sku_rows'] if has_next else [],
             'offset':offset,'next_offset':next_offset,'total_index_hits':None}
    if has_next and 'variant_rows' in report['pages'][-1]:
        state['category_boundary_variants'] = report['pages'][-1]['variant_rows']
    depth = dict(source=SOURCE,store=branch,channel='direct',query='',ids=sorted(queue['observed_skus']),
        scope=SCOPE,pass_context=[SCOPE,sap,category],offset=offset,
        observed_at=observed_at,pages_read=len(windows),complete=not has_next,next_offset=next_offset,
        published_category=category_info,sku_categories=memberships,sku_prices=prices,
        sku_card_observations=cards,variant_anchors=variants)
    return state, depth


def category_request(state):
    store = state['store']
    return SearchRequest(query=state['query'],sources=[SOURCE],location=Location(
        address=store['address'],latitude=store['latitude'],longitude=store['longitude'],source='selected_store'))


def import_category_pass(runtime, report, store_id):
    from .catalog_queue import CatalogQueue

    store_id = str(store_id)
    state, depth = category_batch(report, store_id)
    queue = CatalogQueue(runtime)
    queue.save_perekrestok_category(category_request(state),state,depth)
    queue.project_depth()
    written = CatalogProgress(runtime).saved_pass(SOURCE,store_id,'direct','',depth['pass_context'])
    return {'source':SOURCE,'store_id':store_id,'category_id':state['perekrestok_category']['category_id'],
            'pages_read':written['pages'],
            'read_skus':len(written['ids']),'end_of_feed_reported':written['end_reached'],
            'full_assortment_verified':False}


def category_access_pause(engine, store_id):
    from .background_maintenance import read_status
    from .perekrestok import perekrestok_access_retry_after

    runtime = engine.transport.runtime
    queue = engine.catalog_queue
    background = read_status(runtime)
    return max(queue.source_retry_after(SOURCE), queue.perekrestok_branch_retry_after(store_id),
               perekrestok_access_retry_after(runtime), background.get('source_paused_until',{}).get(SOURCE,0),
               background.get('branch_paused_until',{}).get(f'{SOURCE}:{store_id}',0))


def save_branch_access_pause(queue, store_id, report, retry_after):
    if report.get('failure_scope')=='branch' and report.get('http_status') in {401,403,429}:
        queue.pause_perekrestok_branch(store_id,retry_after)
        return True
    return False


def started_category_response(row, status):
    state = row['state']
    category = state['perekrestok_category']
    return {'status':status,'source':SOURCE,'scope':SCOPE,'queue_id':row['id'],'cursor_status':row['status'],
            'store_id':state['store']['id'],'category_id':category['category_id'],
            'pages_read':len(category['windows']),'read_skus':len(state['category_seen_ids']),
            'next_position':state['next_offset'],'full_assortment_verified':False,
            'generation':category.get('generation'),'last_attempt':row['last_attempt'],
            'publication_pending':bool(state.get('perekrestok_refresh_from'))}


def category_refresh_pending(runtime, state):
    category = state['perekrestok_category']
    live = CatalogProgress(runtime).saved_pass(SOURCE,state['store']['id'],'direct','',
        (SCOPE,category['selected_sap_id'],category['category_id']))
    return (live or {}).get('published_category', {}).get('generation') != category['generation']


def stage_category_refresh(report, state, depth, previous_anchor):
    category = state['perekrestok_category']
    if (not category.get('generation') or category['generation'] == previous_anchor
            or any(sku is None for page in report['pages'] for sku in page['sku_rows'])):
        raise ValueError('perekrestok_refresh_variants_unverified')
    depth['perekrestok_refresh_from'] = previous_anchor
    if state['next_offset'] is not None:
        state['perekrestok_refresh_from'] = previous_anchor


def catalog_read_failure(engine, store_id, report):
    from .catalog_queue import CURSOR_FAILURE_COOLDOWN

    queue = engine.catalog_queue
    reason = report.get('error_code') or ('worker_unconfigured' if report.get('status')=='disabled' else 'context_unverified')
    scope = report.get('failure_scope')
    retry_after = time.time()+CURSOR_FAILURE_COOLDOWN
    if reason=='cooldown':
        return {'status':'backoff','retry_after':category_access_pause(engine,store_id) or None}
    evidence = catalog_failure_evidence(report)
    if report.get('status')=='network_blocked' and scope!='branch' and reason not in {'timeout','request_budget'}:
        queue.pause_source(SOURCE,retry_after)
        return evidence | {'status':reason,'retry_after':retry_after,'failure_scope':'source'}
    if save_branch_access_pause(queue,store_id,report,retry_after):
        return evidence | {'status':reason,'retry_after':retry_after,'failure_scope':'branch'}
    return evidence | {'status':'time_limit' if reason=='timeout' else reason,'failure_scope':scope}


async def start_menu_candidate(engine, row, budget_seconds):
    state = row['state']
    plan = SimpleNamespace(store_id=state['store']['id'],category_id=state['perekrestok_category']['category_id'])
    return await start_category(engine,plan,budget_seconds,expected_candidate=row)


async def refresh_completed_cursor(engine, row, budget_seconds):
    state = row['state']
    plan = SimpleNamespace(store_id=state['store']['id'],category_id=state['perekrestok_category']['category_id'],
        refresh_completed=True,expected_last_attempt=row['last_attempt'],
        expected_generation=refresh_anchor(state['perekrestok_category']))
    return await start_category(engine,plan,budget_seconds)


async def start_category(engine, plan, budget_seconds, *, expected_candidate=None):
    from .background_maintenance import read_status
    from .budget import current_budget
    from .catalog_queue import CURSOR_FAILURE_COOLDOWN
    from .perekrestok_catalog import inspect_catalog, source_enabled

    result = {'source':SOURCE,'store_id':plan.store_id,'category_id':plan.category_id,
              'pages_read':0,'full_assortment_verified':False}
    if not source_enabled():
        return result | {'status':'excluded_channel'}
    max_requests = 6
    queue = engine.catalog_queue
    async with engine.search_lock:
        candidate = queue.perekrestok_menu_candidate(plan.store_id,plan.category_id)
        if expected_candidate and candidate!=expected_candidate:
            queue.project_depth()
            return result | {'status':'cursor_already_advanced'}
        menu = queue.perekrestok_menu(plan.store_id)
        sap = menu['selected_sap_id'] if menu else None
        existing = queue.perekrestok_category(plan.store_id,plan.category_id,sap=sap)
        explicit_refresh = getattr(plan,'refresh_completed',False)
        previous_anchor = None
        if existing:
            queue.project_depth()
            active = existing['state']
            older_complete = (existing['status'] == 'complete'
                              and observation_day(active['read_at']) != observation_day(time.time()))
            if not (explicit_refresh or older_complete):
                return started_category_response(existing,'already_started')
            accepted = completed_category(engine.transport.runtime,existing)
            if accepted is None:
                if explicit_refresh:
                    return result | {'status':'cursor_already_advanced','failure_scope':'branch'}
                return started_category_response(existing,'already_started')
            previous_anchor = refresh_anchor(accepted['published_category'])
            if explicit_refresh and (previous_anchor != plan.expected_generation
                                     or existing['last_attempt'] != plan.expected_last_attempt):
                return result | {'status':'cursor_already_advanced'}
        elif explicit_refresh:
            return result | {'status':'cursor_already_advanced'}
        pause = category_access_pause(engine,plan.store_id)
        if candidate:
            background = read_status(engine.transport.runtime)
            pause = max(pause,candidate['retry_after'],background.get('cursor_paused_until',{}).get(candidate['id'],0))
        if pause > time.time():
            return result | {'status':'backoff','retry_after':pause}
        if (budget := current_budget.get()) and budget.remaining()<max_requests:
            return result | {'status':'request_budget'}
        report = await inspect_catalog(engine.transport,plan.store_id,category_id=plan.category_id,
                                       max_requests=max_requests,budget_seconds=min(60,budget_seconds))
        if report.get('status')=='observed' and report.get('request_filter')=={'category':plan.category_id}:
            try:
                state,depth = category_batch(report,plan.store_id)
                if menu or previous_anchor:
                    from .continuation import same_branch

                    anchor = existing['state'] if previous_anchor else menu
                    selected_sap = (anchor['perekrestok_category']['selected_sap_id'] if previous_anchor else sap)
                    if (state['perekrestok_category']['selected_sap_id']!=selected_sap
                            or not same_branch(Store.model_validate(state['store']),Store.model_validate(anchor['store']))):
                        raise ValueError('perekrestok_menu_branch_changed')
                if previous_anchor:
                    stage_category_refresh(report,state,depth,previous_anchor)
                    row = queue.save_perekrestok_category(category_request(state),state,depth,
                        expected=existing['last_attempt'],expected_refresh_anchor=previous_anchor,menu=menu)
                else:
                    row = queue.save_perekrestok_category(category_request(state),state,depth,require_unstarted=True,
                                                         expected_candidate=candidate,menu=menu)
            except ValueError:
                report = {'status':'partial','error_code':'context_unverified'}
            else:
                queue.project_depth()
                if row is None or not category_cursor_scope(row['state']):
                    return result | {'status':'cursor_already_advanced'}
                if row['state'] != state:
                    if previous_anchor:
                        return result | {'status':'cursor_already_advanced'}
                    return started_category_response(row,'already_started')
                response = started_category_response(row,'refreshed' if previous_anchor else 'started')
                if previous_anchor:
                    response['publication_pending'] = category_refresh_pending(engine.transport.runtime,state)
                return response
        failure = catalog_read_failure(engine,plan.store_id,report)
        if candidate and failure['status'] not in {'request_budget','time_limit','backoff','excluded_source'}:
            retry_after = failure.get('retry_after') or time.time()+CURSOR_FAILURE_COOLDOWN
            if not queue.pause_perekrestok_menu_candidate(candidate,failure['status'],retry_after):
                return result | {'status':'cursor_already_advanced'}
            failure['retry_after'] = retry_after
        if previous_anchor and failure.get('failure_scope') is None:
            failure['failure_scope'] = 'branch'
        return result | failure


async def continue_category(engine, snapshot, search_id, request, state):
    from .budget import current_budget
    from .perekrestok_catalog import inspect_catalog

    queue = engine.catalog_queue
    active = queue.current(snapshot.request,state)
    result = {'pages_read':0,'search_id':search_id,'full_assortment_verified':False}
    if not active:
        return {**result,'status':'cursor_expired'}
    if active['state'] != state:
        return {**result,'status':'cursor_already_advanced'}
    if state.get('perekrestok_anchor_superseded'):
        return {**result,'status':'category_not_in_latest_menu'}
    if state['next_offset'] is None:
        return {**result,'status':'no_next_page'}
    store_id = state['store']['id']
    pause = max(active.get('retry_after',0),category_access_pause(engine,store_id))
    if pause > time.time():
        return {**result,'status':'backoff','retry_after':pause}
    previous = None
    validation_state = state
    if observation_day(state['read_at']) != observation_day(time.time()):
        validation_state = {**state,'next_offset':0}
    elif state['next_offset']:
        previous = previous_category_report(state)
    max_requests = 7 if previous else 6
    if (budget := current_budget.get()) and budget.remaining() < max_requests:
        return {**result,'status':'request_budget'}
    category_id = state['perekrestok_category']['category_id']
    if previous and saved_category_head(previous,store_id,category_id) is None:
        report = {'status':'partial','error_code':'category_head_unverified'}
    else:
        report = await inspect_catalog(engine.transport,store_id,category_id=category_id,previous=previous,
                                       max_requests=max_requests,budget_seconds=min(60,request.budget_seconds))
    expected = active['last_attempt']
    reason = report.get('error_code')
    if report.get('status') == 'observed':
        try:
            next_state,depth = category_batch(report,store_id,validation_state)
            if refresh_from := state.get('perekrestok_refresh_from'):
                stage_category_refresh(report,next_state,depth,refresh_from)
        except ValueError:
            reason = 'context_unverified'
        else:
            if previous and observation_day(next_state['read_at']) != observation_day(state['read_at']):
                reason = 'category_day_changed'
            else:
                row = queue.save_perekrestok_category(snapshot.request,next_state,depth,expected=expected)
                queue.project_depth()
                if row is None or row['state'] != next_state:
                    return {**result,'status':'cursor_already_advanced'}
                continuation = {'pages_read':depth['pages_read'],'new_catalog_ids':len(depth['ids']),
                                'next_position':next_state['next_offset']}
                publication_pending = bool(state.get('perekrestok_refresh_from')
                    and category_refresh_pending(engine.transport.runtime,next_state))
                return {**result,**continuation,'status':'continued','continuation':continuation,
                        'publication_pending':publication_pending}
    reason = reason or ('worker_unconfigured' if report.get('status') == 'disabled' else 'context_unverified')
    if reason in {'request_budget','timeout','excluded_source'}:
        return {**result,'status':'time_limit' if reason=='timeout' else reason}
    if reason=='cooldown':
        return {**result,'status':'backoff','retry_after':category_access_pause(engine,store_id) or None}
    restart = bool(previous and reason in {'category_page_changed','category_page_overlap','category_day_changed',
                                          'category_head_unverified'})
    scope = report.get('failure_scope')
    blocked = report.get('status') == 'network_blocked' and scope != 'branch'
    row = queue.save_perekrestok_category(snapshot.request,state,expected=expected,error=reason,
                                          restart=restart,source_blocked=blocked)
    if row is None:
        return {**result,'status':'cursor_already_advanced'}
    if restart:
        return {**result,'status':'index_restarted','next_position':0,'reason':reason}
    save_branch_access_pause(queue,store_id,report,row['retry_after'])
    return {**result,'status':reason,'retry_after':row['retry_after'],**catalog_failure_evidence(report),
            'failure_scope':'source' if blocked else scope}


def category_variant_identity(row,sku,variant):
    from .perekrestok_labels import exact_identity

    price = row.get('sku_prices',{}).get(sku,{})
    observed_at = variant.get('observed_at')
    weighted = variant.get('sale_basis')=='kg' or (
        price.get('price_basis')=='kg' and observed_at is not None and price.get('observed_at')==observed_at
        and price.get('amount') is None and price.get('amount_unit','unknown')=='unknown')
    return exact_identity(sku,variant.get('name'),weighted=weighted)


def category_field_coverage(runtime, rows, read_at):
    from .perekrestok_labels import PerekrestokLabels, branch_key, verified_label
    from .perekrestok_photos import PerekrestokPhotos

    identities = {
        row['key']:{sku:key for sku,variant in row.get('variant_anchors',{}).items()
                    if (key := category_variant_identity(row,sku,variant))}
        for row in rows
    }
    keys = list(dict.fromkeys(key for products in identities.values() for key in products.values()))
    as_of = datetime.fromtimestamp(read_at,timezone.utc)
    labels = PerekrestokLabels(runtime).lookup(keys,as_of)
    photos = PerekrestokPhotos(runtime).lookup(keys,read_at)
    summaries = {}
    for row in rows:
        variants = row.get('variant_anchors',{})
        branch = branch_key(row['store']['id'],row['store']['address'])
        nutrition, matched_photos = {}, {}
        for sku,key in identities[row['key']].items():
            saved = verified_label(labels,key,branch,as_of,require_complete=True)
            if saved:
                nutrition[sku] = saved[0].basis
            url = variants[sku].get('photo_url')
            photo = next((photo for _,photo in photos.get(key,()) if photo['url']==url),None)
            if photo:
                matched_photos[sku] = photo
        digests = Counter(photo['sha256'] for photo in matched_photos.values())
        summaries[row['key']] = catalog_field_coverage(row['ids'],price=row.get('sku_prices'),
            availability=row.get('sku_card_observations'),exact_name=identities[row['key']],nutrition=nutrition,
            working_photo={sku for sku,photo in matched_photos.items() if digests[photo['sha256']]==1})
    return summaries
