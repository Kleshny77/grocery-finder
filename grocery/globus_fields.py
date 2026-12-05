"""Verify exact product fields from a saved Globus branch category."""

import asyncio
from collections import Counter
from datetime import datetime, timezone
import re
import time
from uuid import uuid4

import httpx

from .budget import Budget, BudgetExceeded, current_budget
from .catalog_fields import catalog_field_coverage
from .globus_catalog import SKU, category_http_error
from .globus_gallery import gallery_photo
from .globus_nutrition import (CHECKPOINT_SIZE, complete_nutrition, has_spaced_package_separator, read_product_label,
                               validated_nutrition)
from .globus_package_labels import consensus, package_key, read_package_labels
from .globus_queue import SCOPE
from .models import SearchRequest, Store, now
from .normalize import assorted_product, clean
from .preferences import sales_scope_allowed, source_policy
from .product_links import globus_product_path
from .product_media import PHOTO_FORMATS, image_url, verify_photo
from .progress import current_progress, save_progress
from .providers import Globus
from .transport import NeedsLogin, NetworkBlocked


STORE_CONTEXT_REQUESTS = 5
REQUEST_LIMIT = STORE_CONTEXT_REQUESTS + 2 * CHECKPOINT_SIZE
VERIFIED_DETAILS = {'observed', 'label_missing'}
SOURCE_STOPS = {'http_forbidden', 'rate_limited', 'needs_login', 'network_blocked'}
DETAIL_RETRY = 'read_unverified'
SHARED_FIELD_MAX_AGE = 24 * 3600


def _exact_names(row):
    variants = row.get('variant_anchors', {})
    names = {}
    for sku in row['ids']:
        item = variants.get(sku) or {}
        name = item.get('name')
        if (item.get('exact_variant') is True and isinstance(name, str) and 1 <= len(name) <= 500
                and clean(name) and not assorted_product(name)):
            names[sku] = clean(name)
    return names


def field_anchors(row):
    anchors = {}
    for sku, name in _exact_names(row).items():
        item = row['variant_anchors'][sku]
        path = item.get('product_path')
        if (isinstance(sku, str) and sku.strip('0') and SKU.fullmatch(sku)
                and path and globus_product_path(path) == path):
            anchors[sku] = {'sku': sku, 'name': name, 'product_path': path,
                            'photo_url': image_url('globus', item.get('photo_url'))}
    return anchors


def _needs_detail(entry, anchor):
    if not entry:
        return True
    detail = entry['detail']
    if detail['status'] == DETAIL_RETRY:
        return True
    return (detail['status'] == 'identity_unverified' and 'identity_check' not in detail
            and detail.get('selected_store_verified') is True and entry.get('variant_anchor') == anchor
            and detail.get('name') == anchor['name'] and has_spaced_package_separator(anchor['name']))


def _pending(entry, anchor):
    return _needs_detail(entry, anchor) or entry['photo']['state'] == 'pending'


def pending_field_skus(row):
    fields = row.get('sku_fields', {})
    return sorted((sku for sku, anchor in field_anchors(row).items() if _pending(fields.get(sku), anchor)),
                  key=lambda sku: fields.get(sku, {}).get('retry_attempt_at', ''))


def _photo_counts(row):
    variants = row.get('variant_anchors', {})
    return Counter(url for sku in row['ids']
                   if (url := image_url('globus', (variants.get(sku) or {}).get('photo_url'))))


def _working_photo(photo, anchor):
    return (photo['state'] == 'working' and anchor['photo_url'] and photo.get('url') == anchor['photo_url']
            and photo.get('mime') in PHOTO_FORMATS and isinstance(photo.get('sha256'), str)
            and re.fullmatch(r'[a-f0-9]{64}', photo['sha256']) is not None)


def field_summary(row, package_labels):
    anchors = field_anchors(row)
    observations = row.get('sku_fields', {})
    checked = {sku: entry for sku, entry in observations.items() if sku in anchors
               and entry.get('variant_anchor') == anchors[sku] and entry['detail'].get('selected_store_verified') is True}
    verified = {sku: entry for sku, entry in checked.items() if entry['detail']['status'] in VERIFIED_DETAILS}
    failures = Counter(entry['detail']['status'] for sku, entry in checked.items() if sku not in verified)
    nutrition = {}
    photos = {}
    label_counts = Counter()
    for sku, entry in verified.items():
        detail = entry['detail']
        proof, label = consensus(package_labels.get(package_key(anchors[sku], row['store'])), detail)
        try:
            native = detail.get('nutrition')
            native_basis = (validated_nutrition(native).basis if native and complete_nutrition(native) else None)
            label_counts['native_complete'] += native_basis is not None
            if proof:
                if label:
                    nutrition[sku] = label['basis']
                    label_counts['package_photo_completed'] += native_basis is None
                else:
                    label_counts['conflicts'] += 1
            elif native_basis:
                nutrition[sku] = native_basis
        except (TypeError, ValueError):
            pass
        photo = entry['photo']
        if _working_photo(photo,anchors[sku]) or gallery_photo(photo,anchors[sku],row['store']):
            photos[sku] = photo
    urls = _photo_counts(row)
    chosen = Counter(photo['url'] for photo in photos.values())
    hashes = Counter(photo['sha256'] for photo in photos.values())
    unique_photos = {sku for sku,photo in photos.items()
                     if urls[photo['url']] == (0 if photo.get('gallery') else 1)
                     and chosen[photo['url']] == hashes[photo['sha256']] == 1}
    cards = row.get('sku_card_observations', {})
    availability = (sku for sku, card in cards.items() if card.get('exact_variant') is True
                    and card.get('published_availability') in {'available', 'temporarily_unavailable', 'unavailable'})
    total = row.get('total') if (row.get('starts_at_zero') and not row.get('total_changed')
                                 and not row.get('duplicate_or_invalid_ids')) else None
    return {
        'catalog_field_coverage': catalog_field_coverage(row['ids'], reported_total=total, price=row.get('sku_prices', {}),
            availability=availability, nutrition=nutrition, exact_name=_exact_names(row), working_photo=unique_photos),
        'field_audit': {
            'eligible': len(anchors), 'without_variant_anchor': len(row['ids']) - len(anchors),
            'details_verified': len(verified),
            'pending': sum(_pending(checked.get(sku), anchor) for sku, anchor in anchors.items()),
            'reused_from_other_category': sum('reused_from' in entry for entry in verified.values()),
            'detail_failures': dict(sorted(failures.items())),
            'nutrition_evidence': {key: label_counts[key]
                for key in ('native_complete', 'package_photo_completed', 'conflicts')},
            'shared_photo_urls': sum(urls[anchor['photo_url']] > 1 for anchor in anchors.values()),
            'shared_photo_digests': sum(hashes[photo['sha256']] > 1 for photo in photos.values()),
            'physical_stock_verified': False,
        },
    }


def _save(progress, target, observations):
    if not progress.record_globus_fields(target, observations):
        return False
    target.setdefault('sku_fields', {}).update(observations)
    if save := save_progress.get():
        save()
    return True


def _initial_photo(detail, anchor, urls):
    if detail['status'] not in VERIFIED_DETAILS:
        return {'state': 'identity_unverified'}
    url = anchor['photo_url']
    if not url:
        return {'state': 'not_published'}
    return {'state': 'ambiguous_shared' if urls[url] > 1 else 'pending'}


def _reusable_observations(progress, target, pending, anchors, urls, limit):
    from .catalog_progress import card_observed_time
    from .continuation import same_branch
    from .globus_label_store import verified_detail_identity

    target_store = Store.model_validate(target['store'])
    clock = datetime.fromtimestamp(time.time(), timezone.utc)
    latest = clock.timestamp()
    earliest = latest - SHARED_FIELD_MAX_AGE
    sources = {}
    reused = {}
    for sku, entry, source in progress.globus_field_candidates(target, pending):
        if sku in reused or entry['variant_anchor'] != anchors[sku]:
            continue
        key = source['key']
        if key not in sources:
            if same_branch(Store.model_validate(source['store']), target_store):
                sources[key] = field_anchors(source), _photo_counts(source)
            else:
                sources[key] = None
        if (match := sources[key]) is None:
            continue
        source_anchors, source_urls = match
        anchor = anchors[sku]
        photo, detail = entry['photo'], entry['detail']
        if source_anchors.get(sku) != anchor or detail['selected_store_id'] != target_store.id:
            continue
        detail_time = card_observed_time(detail.get('observed_at'))
        if detail_time is None or not earliest <= detail_time <= latest:
            continue
        if photo['state'] == 'working':
            if photo.get('gallery'):
                if not gallery_photo(photo,anchor,target['store']) or urls[photo['url']]:
                    continue
            elif source_urls[anchor['photo_url']] != 1 or not _working_photo(photo,anchor):
                continue
            photo_time = card_observed_time(photo.get('checked_at'))
            if photo_time is None or not detail_time <= photo_time <= latest:
                continue
        elif photo['state'] != 'ambiguous_shared' or not anchor['photo_url']:
            continue
        try:
            if not verified_detail_identity(detail, clock):
                continue
            if detail['status'] == 'observed':
                validated_nutrition(detail.get('nutrition'))
            elif 'nutrition' in detail:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if photo['state'] == 'working' and urls[photo['url']] > 1:
            photo = {'state': 'ambiguous_shared', 'checked_at': photo['checked_at']}
        reused[sku] = {'variant_anchor': anchors[sku], 'detail': detail, 'photo': photo,
                       'reused_from': {'source_category_id': source['published_category']['id'],
                                       'source_generation': source['published_category']['generation']}}
        if len(reused) == limit:
            break
    return reused


def _report(target, progress, *, status=None, **extra):
    summary = field_summary(target, read_package_labels(progress.path.parent, target['ids']))
    audit = summary['field_audit']
    if status is None:
        status = ('field_audit_pending' if audit['pending'] else
                  'field_audit_complete' if audit['eligible'] else 'field_audit_unavailable')
    return {'status': status, **extra, **summary}


async def audit_fields(engine, queue_id, limit, *, expected_last_attempt=None,
                       expected_generation=None, idle_only=False):
    from .catalog_progress import CatalogProgress
    from .catalog_queue import CURSOR_FAILURE_COOLDOWN
    from .continuation import same_branch

    if not source_policy('globus')['search_allowed'] or not sales_scope_allowed('globus', 'direct'):
        return {'status': 'excluded_channel'}
    if type(limit) is not int or limit < 1:
        return {'status': 'globus_field_limit_invalid'}
    if idle_only and (engine.search_lock.busy or engine.search_lock.has_waiters):
        return {'status': 'busy'}
    queue = engine.catalog_queue
    async with engine.search_lock:
        try:
            row = queue.get(queue_id)
        except ValueError:
            return {'status': 'cursor_expired'}
        if expected_last_attempt is not None and row['last_attempt'] != expected_last_attempt:
            return {'status': 'cursor_already_advanced'}
        state = row['state']
        if state['source'] != 'globus' or state.get('scope') != SCOPE or state.get('sales_channel') != 'direct':
            return {'status': 'globus_category_required'}
        if state.get('globus_in_menu') is False:
            return {'status': 'globus_category_not_in_menu'}
        generation = state['globus_generation']
        if expected_generation is not None and expected_generation != generation:
            return {'status': 'catalog_generation_changed'}
        progress = CatalogProgress(engine.transport.runtime)
        target = progress.saved_globus_category(state)
        if target is None:
            return {'status': 'globus_category_pass_required'}
        if (job := current_progress.get()) is not None:
            if job.setdefault('globus_field_generation', generation) != generation:
                return {'status': 'catalog_generation_changed'}
            if save := save_progress.get():
                save()
        checkpoint_size = min(limit, CHECKPOINT_SIZE)
        pending = pending_field_skus(target)
        if not pending:
            return _report(target, progress)

        anchors = field_anchors(target)
        urls = _photo_counts(target)
        # Use the checkpoint for exact saved observations before requesting new cards.
        reused = _reusable_observations(progress, target, pending, anchors, urls, checkpoint_size)
        if reused:
            if not _save(progress, target, reused):
                return {'status': 'catalog_generation_changed'}
        pending = [sku for sku in pending if sku not in reused][:checkpoint_size - len(reused)]
        if not pending:
            return _report(target, progress)
        pause = max(queue.source_retry_after('globus'), row.get('retry_after', 0))
        if pause > time.time():
            return _report(target, progress, status='backoff', retry_after=pause)

        budget = Budget(REQUEST_LIMIT, parent=current_budget.get())
        detail_limit = max(0, budget.remaining() - STORE_CONTEXT_REQUESTS)
        fields = target.get('sku_fields', {})
        unread_details = [sku for sku in pending if _needs_detail(fields.get(sku), anchors[sku])]
        details = unread_details[:detail_limit]
        token = current_budget.set(budget)
        stage = 'directory'
        try:
            async with asyncio.timeout(45):
                if details:
                    reader = Globus(engine.transport)
                    headers = {'X-App-Id': str(uuid4())}
                    store = Store.model_validate(state['store'])
                    request = SearchRequest.model_validate(row['request'])
                    matches = [item for item in await reader.read_directory(request, headers) if item.id == store.id]
                    if len(matches) != 1 or not same_branch(matches[0], store):
                        return _report(target, progress, status='context_unverified', read_failure={'stage': stage})
                    stage = 'context_before'
                    await reader.guest_context(headers, allow_new=True)
                    await reader.select_store_context(headers, store.id)
                    stage = 'detail'
                    staged = {}
                    for sku in details:
                        anchor = anchors[sku]
                        stamp = target['variant_anchors'][sku].get('observed_at')
                        try:
                            staged[sku] = await read_product_label(reader, headers, store.id, sku,
                                (anchor['name'], anchor['product_path'], stamp))
                        except httpx.HTTPStatusError as error:
                            failure = category_http_error(error)
                            if failure['error_code'] in SOURCE_STOPS or 'Retry-After' in error.response.headers:
                                raise
                            staged[sku] = {'status': DETAIL_RETRY, 'observed_at': now(), **failure}
                            break
                        except (httpx.RequestError, ValueError):
                            staged[sku] = {'status': DETAIL_RETRY, 'observed_at': now()}
                            break
                    stage = 'context_after'
                    await reader.confirm_store_context(headers, store.id)
                    confirmed = now()
                    batch = {sku: {'variant_anchor': anchors[sku],
                        'detail': detail | {'selected_store_verified': True, 'context_checked_at': confirmed},
                        'photo': _initial_photo(detail, anchors[sku], urls)} for sku, detail in staged.items()}
                    for sku, entry in batch.items():
                        if entry['detail']['status'] == DETAIL_RETRY:
                            entry['retry_attempt_at'] = entry['detail']['observed_at']
                    if not _save(progress, target, batch):
                        return {'status': 'catalog_generation_changed'}

                stage = 'photo'
                for sku in pending:
                    entry = target.get('sku_fields', {}).get(sku)
                    if not entry or entry['photo']['state'] != 'pending':
                        continue
                    url = anchors[sku]['photo_url']
                    if urls[url] > 1:
                        photo = {'state': 'ambiguous_shared'}
                    else:
                        if budget.remaining() < 1:
                            raise BudgetExceeded
                        try:
                            photo = await verify_photo(engine.transport.http, 'globus', url)
                        except httpx.TimeoutException:
                            photo = {'state': 'unverified', 'checked_at': now()}
                    if photo['state'] == 'unverified':
                        if not _save(progress, target, {sku: dict(entry, retry_attempt_at=photo['checked_at'])}):
                            return {'status': 'catalog_generation_changed'}
                        return _report(target, progress, stop_reason='photo_read_unverified')
                    if not _save(progress, target, {sku: dict(entry, photo=photo)}):
                        return {'status': 'catalog_generation_changed'}
                if details and any(detail['status'] == DETAIL_RETRY for detail in staged.values()):
                    return _report(target, progress, stop_reason='category_detail_unavailable', read_failure={'stage': 'detail'})
                if len(details) < len(unread_details):
                    return _report(target, progress, stop_reason='request_budget')
        except BudgetExceeded:
            return _report(target, progress, stop_reason='request_budget')
        except httpx.HTTPStatusError as error:
            failure = category_http_error(error)
            code = failure['error_code']
            if code in SOURCE_STOPS:
                pause = max(time.time() + CURSOR_FAILURE_COOLDOWN, failure.get('retry_after', 0))
                queue.pause_source('globus', pause)
                return _report(target, progress, status=code, failure_scope='source', retry_after=pause,
                    read_failure={'stage': stage, **failure, 'retry_after': pause})
            return _report(target, progress, stop_reason='category_detail_unavailable',
                           read_failure={'stage': stage, **failure})
        except (NeedsLogin, NetworkBlocked) as error:
            code = 'needs_login' if isinstance(error, NeedsLogin) else 'network_blocked'
            pause = time.time() + CURSOR_FAILURE_COOLDOWN
            queue.pause_source('globus', pause)
            return _report(target, progress, status=code, failure_scope='source', retry_after=pause,
                           read_failure={'stage': stage, 'error_code': code, 'retry_after': pause})
        except (TimeoutError, httpx.RequestError):
            return _report(target, progress, stop_reason='photo_read_unverified' if stage == 'photo'
                           else 'category_detail_unavailable', read_failure={'stage': stage})
        except (PermissionError, ValueError):
            return _report(target, progress, status='context_unverified' if stage.startswith('context') or stage == 'directory'
                           else 'category_detail_unavailable', read_failure={'stage': stage})
        finally:
            current_budget.reset(token)
        return _report(target, progress)
