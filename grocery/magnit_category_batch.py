"""Resume several addressed category reads against one observed Magnit menu."""
import asyncio
import time

import httpx

from .background_maintenance import read_status
from .budget import Budget, BudgetExceeded, current_budget
from .deep_catalog import CatalogSnapshots
from .magnit_scan import (SNAPSHOT_SORTS, UNVERSIONED_RESUME_SECONDS, read_category_menu,
                          scan_snapshot)
from .magnit_tree_evidence import batch_checkpoints
from .offer_state import evidence_age
from .progress import current_progress, save_progress
from .transport import NetworkBlocked


def batch_paused(runtime, store_id):
    state = read_status(runtime)
    return max(state.get('source_paused_until', {}).get('magnit', 0),
               state.get('branch_paused_until', {}).get('magnit:' + store_id, 0)) > time.time()


def complete_listing(snapshot):
    snapshot = snapshot or {}
    listing = snapshot.get('category_listing') or {}
    decision = snapshot.get('snapshot_decision') or {}
    return (decision.get('status') != 'quarantined' and listing.get('declared_count_matched') is True
            and listing.get('head_variants_rechecked') is True)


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
        return 'snapshot_listing_incomplete'
    if decision.get('status') == 'quarantined' and reason != 'unversioned_continuation_expired':
        return reason or 'snapshot_quarantined'
    return None


def category_readout(category, status, snapshot=None, previous=None, reason=None):
    result = {'category_id':category, 'state':status, 'stop_reason':reason}
    if snapshot is not None:
        result.update(snapshot_id=snapshot['id'], next_unread_offset=snapshot['next_unread_offset'],
                      source_expected_count=snapshot['reported_total'], observed_unique_skus=snapshot['unique_skus'],
                      first_observed_at=snapshot['first_observed_at'], last_observed_at=snapshot['end'])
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
            'stop_reason':stop_reason, 'menu_reconfirmed':False,
            'full_assortment_verified':False, 'physical_shelf_verified':False}


async def scan_category_batch(reader, depth, request, candidates, deadline):
    requested = request.snapshot_category_batch
    result = batch_readout(request)
    budget = current_budget.get()
    if len(candidates) != 1:
        return result | {'stop_reason':'branch_context_unverified'}
    if budget is None or budget.remaining() <= 0:
        return result | {'stop_reason':'budget'}

    store, store_type = candidates[0]
    snapshots = CatalogSnapshots(depth.path)
    sort = SNAPSHOT_SORTS[request.snapshot_sort]
    try:
        nodes, menu = observed_menu = await checked_menu(reader, snapshots, store, store_type, deadline)
        result.update(menu)
        missing = [category for category in requested if category not in nodes]
        if missing:
            return result | {'stop_reason':'category_not_in_current_menu', 'missing_category_ids':missing}
        checkpoints = batch_checkpoints(snapshots, store.model_dump(),
                                        {key:nodes[key] for key in requested}, menu | {'sort':sort})
        save_batch_progress(result)

        for category in requested:
            checkpoint = checkpoints.get(category)
            if complete_listing(checkpoint):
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
            previous = checkpoint_to_resume(checkpoint, sort)
            single = request.model_copy(update={
                'snapshot_category_batch':[], 'snapshot_category_id':category,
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
            result['categories'].append(category_readout(category,state,snapshot,previous,reason or unresolved))
            if verified:
                result['pending_category_ids'].remove(category)
            if reason:
                result['stop_reason'] = 'budget' if reason == 'BudgetExceeded' else reason
            save_batch_progress(result)
            if reason:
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
        result['menu_reconfirmed'] = True
        if not result['pending_category_ids']:
            result['status'] = 'complete'
        return result
    except (httpx.HTTPError, BudgetExceeded, NetworkBlocked, asyncio.TimeoutError, ValueError) as error:
        return result | {'stop_reason':str(error) if isinstance(error,ValueError) else type(error).__name__}
