"""Resume several addressed category reads against one observed Magnit menu."""
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from itertools import zip_longest
import time

import httpx

from .background_maintenance import read_status
from .budget import Budget, BudgetExceeded, current_budget
from .deep_catalog import CatalogSnapshots, PRICE_MAX_AGE_SECONDS
from .magnit_listing_fields import link_automatic_listing_fields
from .magnit_scan import (SNAPSHOT_SORTS, UNVERSIONED_RESUME_SECONDS, read_category_menu,
                          scan_snapshot)
from .magnit_tree_evidence import age_filtered_listing, batch_checkpoints, complete_listing, previous_category_checkpoints
from .offer_state import evidence_age
from .progress import current_progress, save_progress
from .transport import NetworkBlocked


ORDER_FAILURES = {'snapshot_boundary_changed', 'snapshot_category_head_mismatch'}


def batch_paused(runtime, store_id):
    state = read_status(runtime)
    return max(state.get('source_paused_until', {}).get('magnit', 0),
               state.get('branch_paused_until', {}).get('magnit:' + store_id, 0)) > time.time()


def checkpoint_to_resume(checkpoint, sort):
    if not checkpoint or checkpoint.get('snapshot_decision') or checkpoint.get('sort') != sort:
        return None
    offset = checkpoint.get('next_unread_offset')
    age = evidence_age(checkpoint.get('start'))
    if type(offset) is int and offset > 0 and age is not None and 0 <= age <= UNVERSIONED_RESUME_SECONDS:
        return checkpoint
    return None


def terminal_failure(snapshot):
    if not snapshot or complete_listing(snapshot):
        return None
    decision = snapshot.get('snapshot_decision') or {}
    reason = decision.get('reason')
    if snapshot.get('reached_tail'):
        if age_filtered_listing(snapshot):
            return 'variants_excluded_by_age_filter'
        return 'snapshot_listing_incomplete'
    if decision.get('status') == 'quarantined' and reason != 'unversioned_continuation_expired':
        return reason or 'snapshot_quarantined'
    return None


def alternate_sort(sort):
    return 'popularity' if sort=='price' else 'price'


def order_failure(checkpoint):
    decision = (checkpoint or {}).get('snapshot_decision') or {}
    reason = decision.get('reason')
    return reason if decision.get('status')=='quarantined' and reason in ORDER_FAILURES else None


def price_refresh_due(checkpoint):
    observed = checkpoint.get('first_observed_at') or checkpoint.get('end')
    age = evidence_age(observed)
    return age is not None and age > PRICE_MAX_AGE_SECONDS


def category_plan(primary, secondary, requested_sort):
    other_sort = alternate_sort(requested_sort)
    alternatives = ((primary,requested_sort),(secondary,other_sort))
    completed = [(checkpoint,sort) for checkpoint,sort in alternatives if complete_listing(checkpoint)]
    if completed:
        latest, sort = max(completed,key=lambda pair:pair[0]['end'])
        if price_refresh_due(latest):
            for checkpoint, candidate_sort in alternatives:
                if checkpoint_to_resume(checkpoint,SNAPSHOT_SORTS[candidate_sort]):
                    return checkpoint, candidate_sort, None
        return latest, sort, None
    if order_failure(primary) and not terminal_failure(secondary):
        return secondary, other_sort, primary
    if order_failure(secondary) and not terminal_failure(primary):
        return primary, requested_sort, secondary
    if primary is None and checkpoint_to_resume(secondary,SNAPSHOT_SORTS[other_sort]):
        return secondary, other_sort, None
    return primary, requested_sort, None


def discovery_order(entries, nodes, last_attempt_by_root):
    # Keep leaves ahead of parents. Give each top-level menu branch a slot
    # before reading a second new category from any one branch.
    groups = {False: defaultdict(list), True: defaultdict(list)}
    for entry in sorted(entries):
        has_children, _, category = entry
        groups[has_children][nodes[category]['path'][0]['id']].append(entry)
    result = []
    for group in groups.values():
        order = sorted(group,key=lambda root:(last_attempt_by_root[root],group[root][0]))
        result.extend(entry for wave in zip_longest(*(group[root] for root in order))
                      for entry in wave if entry is not None)
    return result


def select_categories(nodes, checkpoints, alternate, requested_sort, limit, *, previous_menu=None):
    queues = {state:[] for state in ('resumable','recoverable','not_read','restartable','unresolved',
                                     'already_read','refreshable','recheck_previous_menu')}
    previous_menu = previous_menu or {}
    plans = {}
    last_attempt_by_root = defaultdict(str)
    for category, node in nodes.items():
        primary, secondary = checkpoints.get(category), alternate.get(category)
        checkpoint, sort, failed = plans[category] = category_plan(primary,secondary,requested_sort)
        root = node['path'][0]['id']
        last_attempt_by_root[root] = max(last_attempt_by_root[root],
                                         (primary or {}).get('start',''), (secondary or {}).get('start',''))
        if complete_listing(checkpoint):
            failed_recently = any(terminal_failure(candidate)
                                  and (age := evidence_age(candidate['start'])) is not None
                                  and 0 <= age < UNVERSIONED_RESUME_SECONDS
                                  for candidate in (primary,secondary))
            state = 'refreshable' if price_refresh_due(checkpoint) and not failed_recently else 'already_read'
        elif terminal_failure(checkpoint):
            state = 'unresolved'
        elif checkpoint_to_resume(checkpoint,SNAPSHOT_SORTS[sort]):
            state = 'resumable'
        elif failed:
            state = 'recoverable'
        elif checkpoint is None and category in previous_menu:
            state = 'recheck_previous_menu'
        else:
            state = 'restartable' if checkpoint else 'not_read'
        # Preserve open cursors first, then recover a rejected order before new sections.
        queues[state].append((bool(node['child_ids']), (checkpoint or {}).get('start',''), category))
    open_work = sorted(queues['resumable']) + sorted(queues['recoverable'])
    discovery = (discovery_order(queues['not_read'], nodes, last_attempt_by_root)
                 + discovery_order(queues['restartable'], nodes, last_attempt_by_root))
    refreshable = sorted(queues['refreshable'],key=lambda item:(item[1],item[2]))
    rechecks = sorted(queues['recheck_previous_menu'])
    if open_work or discovery:
        refreshable = refreshable[:1] if not queues['resumable'] and limit>1 else []
    # Start a new section before historical rechecks can exhaust the request budget.
    # Resume open pages and recover rejected ordering first.
    scheduled = open_work + refreshable + discovery[:1] + rechecks + discovery[1:]
    selected = [entry[2] for entry in scheduled[:limit]]
    return selected, {state:len(queue) for state, queue in queues.items()}, plans


def category_readout(category, status, snapshot=None, previous=None, reason=None):
    result = {'category_id':category, 'state':status, 'stop_reason':reason}
    if snapshot is not None:
        result.update(snapshot_id=snapshot['id'], sort=snapshot['sort']['type'], next_unread_offset=snapshot['next_unread_offset'],
                      source_expected_count=snapshot['reported_total'], observed_unique_skus=snapshot['unique_skus'],
                      first_observed_at=snapshot['first_observed_at'], last_observed_at=snapshot['end'],
                      excluded_adult_skus=(snapshot.get('category_listing') or {}).get('excluded_adult_skus', 0))
    if previous:
        result['resumed_from_offset'] = previous['next_unread_offset']
    return result


def save_batch_progress(result):
    progress = current_progress.get()
    if progress is not None:
        progress['partial'] = {**result, 'categories':list(result['categories']),
                               'pending_category_ids':list(result['pending_category_ids'])}
    if save := save_progress.get():
        save()


async def checked_menu(reader, snapshots, store, store_type, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise asyncio.TimeoutError
    nodes, menu = await asyncio.wait_for(read_category_menu(reader,store,store_type,snapshots),remaining)
    if not nodes or not menu:
        raise ValueError('category_context_mismatch')
    return nodes, menu


def batch_readout(request, stop_reason=None):
    return {'source':'magnit', 'sales_channel':'magnit_in_store', 'scope':'published_product_category_batch',
            'status':'partial', 'store_id':request.store_ids[0], 'categories':[],
            'pending_category_ids':list(request.snapshot_category_batch),
            **({'selection_limit':request.snapshot_next_categories} if request.snapshot_next_categories else {}),
            'stop_reason':stop_reason, 'menu_reconfirmed':False,
            'full_assortment_verified':False, 'physical_shelf_verified':False}


def link_completed_categories(snapshots, store, nodes, menu, categories):
    clock = datetime.now(timezone.utc)
    for sort, options in SNAPSHOT_SORTS.items():
        completed = {row['category_id']:row['snapshot_id'] for row in categories
                     if row['state'] in {'read','already_read'} and row['sort']==sort}
        if not completed:
            continue
        latest = batch_checkpoints(snapshots,store,{key:nodes[key] for key in completed},menu | {'sort':options})
        for category, ident in completed.items():
            checkpoint = latest.get(category)
            if complete_listing(checkpoint) and checkpoint['id']==ident:
                link_automatic_listing_fields(snapshots,ident,clock)


async def scan_category_batch(reader, depth, request, candidates, deadline):
    requested = request.snapshot_category_batch
    automatic = request.snapshot_next_categories
    result = batch_readout(request)
    budget = current_budget.get()
    if len(candidates) != 1:
        return result | {'stop_reason':'branch_context_unverified'}
    if budget is None or budget.remaining() <= 0:
        return result | {'stop_reason':'budget'}

    store, store_type = candidates[0]
    snapshots = CatalogSnapshots(depth.path)
    requested_sort = request.snapshot_sort
    other_sort = alternate_sort(requested_sort)
    alternate = {}
    previous_menu = {}
    try:
        nodes, menu = observed_menu = await checked_menu(reader, snapshots, store, store_type, deadline)
        result.update(menu)
        missing = [category for category in requested if category not in nodes]
        if missing:
            return result | {'stop_reason':'category_not_in_current_menu', 'missing_category_ids':missing}
        inspected = nodes if automatic else {key:nodes[key] for key in requested}
        branch = store.model_dump()
        checkpoints = await asyncio.to_thread(batch_checkpoints, snapshots, branch, inspected,
                                             menu | {'sort':SNAPSHOT_SORTS[requested_sort]}, include_failed_heads=bool(automatic))
        if automatic:
            alternate = await asyncio.to_thread(batch_checkpoints,snapshots,branch,inspected,
                                                menu | {'sort':SNAPSHOT_SORTS[other_sort]},include_failed_heads=True)
            unread = {key:node for key,node in nodes.items() if key not in checkpoints and key not in alternate}
            previous_menu = await asyncio.to_thread(previous_category_checkpoints, snapshots, branch, unread, menu)
            requested, counts, plans = select_categories(nodes,checkpoints,alternate,requested_sort,automatic,
                                                        previous_menu=previous_menu)
            result.update(selected_category_ids=requested, pending_category_ids=list(requested),
                          category_candidates=counts)
        else:
            plans = {key:(checkpoints.get(key),requested_sort,None) for key in requested}
        save_batch_progress(result)

        for category in requested:
            checkpoint, sort, recovering = plans[category]
            refreshing = bool(automatic and complete_listing(checkpoint) and price_refresh_due(checkpoint))
            if complete_listing(checkpoint) and not refreshing:
                result['categories'].append(category_readout(category, 'already_read', checkpoint))
                result['pending_category_ids'].remove(category)
                save_batch_progress(result)
                continue
            if unresolved := terminal_failure(checkpoint):
                result['categories'].append(category_readout(category,'unresolved',checkpoint,reason=unresolved))
                save_batch_progress(result)
                continue
            if batch_paused(reader.t.runtime, store.id):
                result['stop_reason'] = 'source_paused'
                break
            remaining = budget.remaining()
            if remaining < 2 or time.monotonic() >= deadline:
                result['stop_reason'] = 'budget'
                break
            previous = checkpoint_to_resume(checkpoint, SNAPSHOT_SORTS[sort])
            single = request.model_copy(update={
                'snapshot_category_batch':[], 'snapshot_next_categories':0, 'snapshot_category_id':category,
                'snapshot_sort':sort,
                'snapshot_id':previous['id'] if previous else None,
                'page_offset':previous['next_unread_offset'] if previous else 0,
            })
            # Leave one request for the final menu read. Both budgets account for
            # the same outgoing request through the normal HTTP hooks.
            token = current_budget.set(Budget(remaining - 1, parent=budget))
            try:
                response = await scan_snapshot(reader,depth,single,candidates,deadline,observed_menu=observed_menu)
            finally:
                current_budget.reset(token)
            snapshot = response.get('snapshot')
            reason = response.get('stop_reason')
            if snapshot is None or response.get('status') == 'error':
                reason = reason or 'category_read_unverified'
            verified = not reason and complete_listing(snapshot)
            unresolved = terminal_failure(snapshot)
            state = 'read' if verified else 'unresolved' if unresolved else 'partial'
            readout = category_readout(category,state,snapshot,previous,reason or unresolved)
            if recovering:
                readout['retry_of_snapshot_id'] = recovering['id']
            if refreshing:
                readout['refresh_of_snapshot_id'] = checkpoint['id']
            if category in previous_menu:
                readout['rechecked_from_snapshot_id'] = previous_menu[category]
            continue_batch = automatic and reason in ORDER_FAILURES and order_failure(snapshot)
            if continue_batch and not recovering and not terminal_failure(alternate.get(category)):
                readout['alternate_sort_pending'] = alternate_sort(sort)
            result['categories'].append(readout)
            if verified:
                result['pending_category_ids'].remove(category)
            if reason and not continue_batch:
                result['stop_reason'] = 'budget' if reason == 'BudgetExceeded' else reason
            save_batch_progress(result)
            if reason and not continue_batch:
                break

        if result['stop_reason'] not in (None, 'budget'):
            return result
        if batch_paused(reader.t.runtime, store.id):
            return result | {'stop_reason':'source_paused'}
        if budget.remaining() <= 0 or time.monotonic() >= deadline:
            return result | {'stop_reason':'menu_recheck_budget'}
        _, after = await checked_menu(reader, snapshots, store, store_type, deadline)
        result['last_menu_observed_at'] = after['menu_observed_at']
        if (after['menu_sha256'], after['menu_first_observed_at']) != (menu['menu_sha256'], menu['menu_first_observed_at']):
            return result | {'stop_reason':'catalog_tree_changed', 'pending_category_ids':requested}
        await asyncio.to_thread(link_completed_categories,snapshots,branch,nodes,after,result['categories'])
        result['menu_reconfirmed'] = True
        if automatic and not requested and counts['unresolved']:
            result['stop_reason'] = 'category_gaps_require_review'
        elif not result['pending_category_ids']:
            result['status'] = 'complete'
        return result
    except (httpx.HTTPError, BudgetExceeded, NetworkBlocked, asyncio.TimeoutError, ValueError) as error:
        return result | {'stop_reason':str(error) if isinstance(error,ValueError) else type(error).__name__}
