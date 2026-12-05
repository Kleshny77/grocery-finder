"""Bounded exact-label reads for a saved, address-verified category."""

import asyncio
from datetime import datetime, timezone
import sqlite3
import time

from .budget import Budget, BudgetExceeded, current_budget
from .catalog_progress import CatalogProgress
from .catalog_queue import perekrestok_cursor_eligible
from .continuation import same_branch
from .deep_catalog import kbju_complete
from .models import SourceResult, Store
from .perekrestok import Perekrestok
from .perekrestok_catalog import (LABEL_CHECKPOINT_SIZE, LABEL_SELECTION_REQUESTS, read_label_checkpoint,
                                  select_catalog_store, source_enabled)
from .perekrestok_labels import PerekrestokLabels, branch_key, label_record, timestamp, verified_label
from .perekrestok_progress import (SCOPE, SOURCE, catalog_read_failure, category_access_pause,
                                    category_field_coverage, category_variant_identity)
from .progress import current_job_id
from .worker_limit import catalog_slot


LABEL_RECHECK_SECONDS = 24 * 60 * 60
CONTEXT_REQUESTS = LABEL_SELECTION_REQUESTS + 1


def category_target(runtime, row):
    state = row['state']
    if (row['status'] != 'complete' or state.get('source') != SOURCE or state.get('scope') != SCOPE
            or state.get('sales_channel') != 'direct' or not perekrestok_cursor_eligible(state)):
        return None
    category = state['perekrestok_category']
    if not category.get('generation'):
        return None
    store = state['store']
    target = CatalogProgress(runtime).saved_pass(SOURCE, store['id'], 'direct', '',
        (SCOPE, category['selected_sap_id'], category['category_id']))
    if (target is None or not target['end_reached'] or not target['starts_at_zero']
            or target.get('duplicate_or_invalid_ids') or target.get('published_category') != category
            or not same_branch(Store.model_validate(target['store']), Store.model_validate(store))):
        return None
    return target


def pending_labels(labels, target, now):
    variants = target.get('variant_anchors', {})
    identities = {sku: identity for sku in target['ids'] if sku in variants
                  and (identity := category_variant_identity(target, sku, variants[sku]))}
    branch = branch_key(target['store']['id'], target['store']['address'])
    sap = target['published_category']['selected_sap_id']
    read_at = datetime.fromtimestamp(now, timezone.utc)
    saved = labels.lookup(list(identities.values()), read_at, strict=True)
    delays = labels.audit_delays(branch, sap, now)
    pending = {sku: identity for sku, identity in identities.items()
               if not verified_label(saved, identity, branch, read_at, require_complete=True)}
    ready = {sku: identity for sku, identity in pending.items() if identity not in delays}
    return {
        'eligible': len(identities), 'pending': len(pending), 'ready': ready,
        'retry_after': min(delays[identity] for identity in pending.values()) if pending and not ready else 0,
    }


def field_plan(runtime, row, *, now):
    try:
        if target := category_target(runtime, row):
            plan = pending_labels(PerekrestokLabels(runtime), target, now)
            return {key: plan[key] for key in ('eligible', 'pending', 'retry_after')} | {
                'generation': target['published_category']['generation']}
    except (OSError, sqlite3.Error):
        # A local read failure must not make all labels look missing to the scheduler.
        return None


def audit_report(runtime, target, result):
    coverage = category_field_coverage(runtime, [target], time.time())[target['key']]
    return result | {'field_coverage': coverage}


def audit_outcomes(attempts, selected):
    records, outcomes = [], []
    for (sku, identity), attempt in zip(selected.items(), attempts, strict=True):
        observed = timestamp(attempt['observed_at'])
        checked = timestamp(attempt['context_checked_at'])
        if attempt['requested_sku'] != sku or not observed <= checked <= datetime.now(timezone.utc):
            raise ValueError('perekrestok_label_checkpoint_unverified')
        complete = kbju_complete(attempt.get('nutrition'))
        record = label_record(attempt) if attempt.get('nutrition_verified') is True else None
        if complete and record is None or record is not None and record[:4] != identity:
            raise ValueError('perekrestok_label_checkpoint_unverified')
        if record is not None:
            records.append(record)
        outcome = 'complete' if complete else attempt.get('error_code') or 'incomplete_label'
        delay = checked.timestamp() + LABEL_RECHECK_SECONDS
        outcomes.append((*identity, observed.isoformat(), checked.isoformat(), outcome, delay))
    return records, outcomes


async def read_group(transport, target, selected, maximum, seconds):
    store = Store.model_validate(target['store'])
    sap = target['published_category']['selected_sap_id']
    reader = Perekrestok(transport)
    candidates = [(sku, target['variant_anchors'][sku]['name']) for sku in selected]
    context = {'store_id': store.id, 'store_address': store.address, 'sap_id': sap,
               'weighted_skus': {sku for sku, identity in selected.items() if identity[-1] == 'kg'}}

    async def read():
        current, current_sap = await select_catalog_store(reader, store.id)
        if current_sap != sap or not same_branch(current, store):
            return {'status': 'context_unverified', 'failure_scope': 'branch', 'error_code': 'context_unverified'}
        return await read_label_checkpoint(reader, context, current, sap, candidates)

    budget = Budget(maximum, parent=current_budget.get())
    token = current_budget.set(budget)
    try:
        # The caller owns the ordinary cross-process worker slot from selection through commit.
        attempts = await asyncio.wait_for(reader._run_worker(read, ready_timeout=min(45, seconds)), seconds)
    except TimeoutError:
        attempts = {'status': 'partial', 'error_code': 'timeout'}
    except BudgetExceeded:
        attempts = {'status': 'partial', 'error_code': 'request_budget'}
    finally:
        current_budget.reset(token)
    if isinstance(attempts, SourceResult):
        attempts = attempts.model_dump(include={'status', 'error_code'}) | {
            key: value for key, value in attempts.browser_evidence.items() if key in {'failure_scope', 'http_status'}}
    return attempts, {'used': budget.used, 'limit': maximum}


async def audit_labels(engine, queue_id, limit, budget_seconds, *, expected_last_attempt=None,
                       expected_generation=None, idle_only=False):
    if not source_enabled():
        return {'status': 'excluded_channel'}
    if idle_only and (engine.search_lock.busy or engine.search_lock.has_waiters):
        return {'status': 'busy'}
    if type(limit) is not int or not 1 <= limit <= LABEL_CHECKPOINT_SIZE:
        return {'status': 'perekrestok_label_limit_invalid'}
    transport = engine.transport
    queue, runtime = engine.catalog_queue, transport.runtime
    labels = PerekrestokLabels(runtime)
    async with engine.search_lock, catalog_slot(runtime, transport.background_catalog_lock):
        try:
            return await audit_locked(engine, labels, queue_id, limit, budget_seconds,
                                      expected_last_attempt, expected_generation)
        except (OSError, sqlite3.Error):
            return {'status': 'perekrestok_label_store_unavailable'}


async def audit_locked(engine, labels, queue_id, limit, budget_seconds, expected_last_attempt, expected_generation):
    queue, runtime = engine.catalog_queue, engine.transport.runtime
    job_id = current_job_id.get()
    receipt = labels.audit_receipt(job_id) if job_id else None
    try:
        row = queue.get(queue_id)
    except ValueError:
        return receipt or {'status': 'cursor_expired'}
    target = category_target(runtime, row)
    if receipt:
        if target and target['published_category']['generation'] == receipt['generation']:
            return audit_report(runtime, target, receipt)
        return receipt
    if expected_last_attempt is not None and row['last_attempt'] != expected_last_attempt:
        return {'status': 'cursor_already_advanced'}
    if target is None:
        return {'status': 'perekrestok_category_pass_required'}
    category = target['published_category']
    generation, sap = category['generation'], category['selected_sap_id']
    if expected_generation != generation:
        return {'status': 'catalog_generation_changed'}

    store = target['store']
    pause = max(category_access_pause(engine, store['id']), row.get('retry_after', 0))
    if pause > time.time():
        return {'status': 'backoff', 'retry_after': pause}
    plan = pending_labels(labels, target, time.time())
    field_audit = {'eligible': plan['eligible'], 'pending_before_read': plan['pending'], 'labels_written': 0}
    result = {'status': 'labels_audited', 'source': SOURCE, 'store_id': store['id'], 'generation': generation,
              'category_id': category['category_id'], 'field_audit': field_audit}
    if not plan['ready']:
        if plan['pending']:
            result.update(status='backoff', retry_after=plan['retry_after'])
        return audit_report(runtime, target, result)
    selected = dict(list(plan['ready'].items())[:limit])
    maximum = CONTEXT_REQUESTS + len(selected)
    if (budget := current_budget.get()) and budget.remaining() < maximum:
        return result | {'status': 'request_budget'}
    attempts, used = await read_group(engine.transport, target, selected, maximum, min(60, budget_seconds))
    result['request_budget'] = used
    if isinstance(attempts, dict):
        return audit_report(runtime, target, result | catalog_read_failure(engine, store['id'], attempts))
    try:
        records, outcomes = audit_outcomes(attempts, selected)
    except (KeyError, TypeError, ValueError):
        return result | {'status': 'context_unverified'}
    field_audit['attempted'] = len(outcomes)
    field_audit['outcomes'] = {outcome[0]: outcome[-2] for outcome in outcomes}
    branch = branch_key(store['id'], store['address'])
    committed = queue.save_perekrestok_label_audit(row, lambda: labels.save_audit(
        branch, sap, outcomes, records, job_id, result))
    return audit_report(runtime, target, committed) if committed else {'status': 'catalog_generation_changed'}
