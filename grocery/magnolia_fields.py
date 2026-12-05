"""Verify exact variants from one saved Magnolia category pass."""
import asyncio
from collections import Counter
import re
import time

import httpx

from .budget import BudgetExceeded
from .catalog_fields import catalog_field_coverage
from .magnolia_categories import BASE, CATEGORY_SCOPE
from .models import SearchRequest, Store, now
from .product_media import image_url, verify_photo


MEASURE_BY_BASIS = {'package':'шт', 'kg':'кг', 'liter':'л'}
MAX_PHOTO_CANDIDATES = 5
REQUEST_INTERVAL = 1
NUTRITION_FIELDS = ('kcal', 'protein', 'fat', 'carbs')


def missing_nutrition_fields(label):
    ranges = label.get('ranges') or {}
    return [name for name in NUTRITION_FIELDS if label.get(name) is None and name not in ranges]


def _anchor(sku, name, path, measure, photos=()):
    if (isinstance(sku,str) and sku.isascii() and sku.isdecimal() and isinstance(name,str) and name.strip()
            and isinstance(path,str) and re.fullmatch(r'/catalog/[A-Za-z0-9_-]+/',path)
            and measure in MEASURE_BY_BASIS.values()):
        urls = list(dict.fromkeys(url for value in photos if (url := image_url('magnolia',value))))
        return {'sku':sku,'name':name,'path':path,'measure':measure,'photo_urls':urls[:MAX_PHOTO_CANDIDATES]}
    return None


def category_anchors(boundary, photos=None):
    photos = photos or {}
    return {sku:anchor for sku,name,path,measure in boundary
            if (anchor := _anchor(sku,name,path,measure,photos.get(sku,()))) is not None}


def field_anchors(row):
    variants = row.get('variant_anchors',{})
    if len(variants)==len(row['ids']):
        return variants
    # Older category passes retained only the cards with proven prices.
    result = {}
    for sku, price in row.get('sku_prices', {}).items():
        url = price.get('url') or ''
        if (sku not in variants and price.get('catalog_product_id') == sku
                and price.get('price_context_method') == 'magnolia_published_category_pickup'
                and url.startswith(BASE + '/catalog/')):
            if anchor := _anchor(sku, price.get('name'),url[len(BASE):],MEASURE_BY_BASIS.get(price.get('price_basis'))):
                result[sku] = anchor
    return result | variants


def field_summary(row):
    anchors = field_anchors(row)
    fields = row.get('sku_fields',{})
    reused = row.get('reused_fields',{})
    checked = {sku:entry for sku,entry in fields.items() if sku in anchors and entry.get('detail_status')=='verified'}
    failures = Counter(entry['detail_status'] for sku,entry in fields.items()
                       if sku in anchors and entry['detail_status'] not in {'verified','pending'})
    nutrition, partial_labels = {}, {}
    for sku, entry in checked.items():
        label = entry['nutrition']
        basis = label.get('basis')
        if basis not in ('100g', '100ml'):
            continue
        missing = missing_nutrition_fields(label)
        if not missing:
            nutrition[sku] = basis
        elif len(missing) < len(NUTRITION_FIELDS):
            partial_labels[sku] = missing
    photos = {sku for sku,entry in checked.items() if entry['photo']['state']=='working'}
    related_labels = {sku:entry['nutrition']['basis'] for sku,entry in reused.items()
                      if 'nutrition' in entry and sku not in nutrition}
    related_partial = {sku:entry['partial_nutrition']['missing_fields'] for sku,entry in reused.items()
                       if 'partial_nutrition' in entry and sku not in checked}
    complete_labels = nutrition | related_labels
    partial_labels = {sku:missing for sku,missing in (partial_labels | related_partial).items()
                      if sku not in complete_labels}
    missing_fields = Counter(name for missing in partial_labels.values() for name in missing)
    related_photos = {sku for sku,entry in reused.items() if 'photo' in entry and sku not in photos}
    total = row.get('total') if (row['starts_at_zero'] and not row.get('total_changed')
                                 and not row.get('duplicate_or_invalid_ids')) else None
    return {
        'field_coverage':catalog_field_coverage(row['ids'], reported_total=total, price=row.get('sku_prices',{}),
            availability=(sku for sku,entry in checked.items() if entry['published_availability']!='unknown'),
            nutrition=complete_labels, exact_name=anchors, working_photo=photos | related_photos),
        'field_audit':{
            'eligible':len(anchors), 'without_variant_anchor':len(row['ids'])-len(anchors),
            'details_verified':len(checked), 'pending':len(pending_field_skus(row)),
            'reused_nutrition':len(related_labels), 'reused_photos':len(related_photos),
            'reused_partial_nutrition':len(related_partial),
            'nutrition_labels':{
                'partial':len(partial_labels),
                'no_usable_label':len(checked.keys() - (complete_labels.keys() | partial_labels.keys())),
                'missing_fields_in_partial':dict(sorted(missing_fields.items())),
            },
            'detail_failures':dict(sorted(failures.items())),
            'physical_stock_verified':False,
        },
    }


def _pending(fields):
    return fields is None or fields['detail_status']=='pending' or fields.get('photo',{}).get('state')=='pending'


def pending_field_skus(row):
    fields = row.get('sku_fields',{})
    reused = row.get('reused_fields',{})
    reusable = {sku for sku, proof in reused.items()
                if 'photo' in proof and ('nutrition' in proof or 'partial_nutrition' in proof)}
    pending = (sku for sku in field_anchors(row) if _pending(fields.get(sku))
               and sku not in reusable)
    return sorted(pending,key=lambda sku: fields.get(sku,{}).get('retry_attempt_at',''))


def catalogue_field_target(progress, state, path, *, indices=None, clock=None):
    from .continuation import same_branch
    from .magnolia_field_store import reusable_category_fields

    store = Store.model_validate(state['store'])
    target = progress.saved_magnolia_category(store.id,state['query'],path)
    if not target or target['scope']!=CATEGORY_SCOPE or not same_branch(Store.model_validate(target['store']),store):
        return None
    expected = state['magnolia_category']
    if any((target.get('published_category') or {}).get(key)!=expected[key] for key in ('path','title','path_titles')):
        return None
    clock = time.time() if clock is None else clock
    indices = {} if indices is None else indices
    if store.id not in indices:
        indices[store.id] = progress.magnolia_field_index(store.id,clock)
    target['reused_fields'] = reusable_category_fields(target,indices[store.id],clock)
    return target


class GenerationChanged(Exception):
    pass


def _save(progress, target, sku, anchor, fields):
    from .progress import save_progress

    fields = dict(fields,variant_anchor=anchor)
    if not progress.record_magnolia_fields(target,sku,anchor,fields):
        raise GenerationChanged
    target.setdefault('sku_fields',{})[sku] = fields
    if save := save_progress.get():
        save()


async def _detail(client, anchor, store, region):
    from .magnolia import check_response, parse_category_card_fields

    url = BASE + anchor['path']
    try:
        response = await client.get(url, follow_redirects=False)
    except httpx.RequestError:
        return {'detail_status':'pending','retry_attempt_at':now(),'source_url':url}
    if str(response.url) != url:
        raise ValueError('category_detail_context_unverified')
    if response.status_code in (404,410) and 'retry-after' not in response.headers:
        return {'detail_status':'not_found','observed_at':now(),'source_url':url}
    if 500 <= response.status_code < 600 and 'retry-after' not in response.headers:
        return {'detail_status':'pending','retry_attempt_at':now(),'source_url':url}
    check_response(response)
    fields = parse_category_card_fields(response.text,store,region,anchor,now())
    if fields is None:
        return {'detail_status':'identity_changed','observed_at':now(),'source_url':url}
    candidates = list(dict.fromkeys(fields.pop('photo_urls') + anchor['photo_urls']))[:MAX_PHOTO_CANDIDATES]
    return dict(fields, detail_status='verified', source_url=url, photo_candidates=candidates,
                photo={'state':'pending','position':0} if candidates else {'state':'not_published'})


async def audit_fields(engine, queue_id, limit, *, expected_last_attempt=None, idle_only=False, target_sku=None):
    from .catalog_progress import CatalogProgress
    from .catalog_queue import CURSOR_FAILURE_COOLDOWN, magnolia_cursor_scope
    from .continuation import same_branch
    from .magnolia import Magnolia, access_reason, category_http_failure, read_directory, select_pickup
    from .magnolia_field_store import reusable_category_fields
    from .preferences import sales_scope_allowed
    from .progress import current_progress, save_progress

    if not sales_scope_allowed('magnolia','direct'):
        return {'status':'excluded_channel'}
    queue = engine.catalog_queue
    if idle_only and (engine.search_lock.busy or engine.search_lock.has_waiters):
        return {'status':'busy'}
    async with engine.search_lock:
        try:
            row = queue.get(queue_id)
        except ValueError:
            return {'status':'cursor_expired'}
        if expected_last_attempt is not None and row['last_attempt'] != expected_last_attempt:
            return {'status':'cursor_already_advanced'}
        state = row['state']
        if not (category := magnolia_cursor_scope(state)):
            return {'status':'magnolia_category_required'}
        store = Store.model_validate(state['store'])
        progress = CatalogProgress(engine.transport.runtime)
        target = catalogue_field_target(progress,state,category[1])
        if target is None:
            return {'status':'magnolia_category_pass_required'}
        if (job := current_progress.get()) is not None:
            generation = [target['key'],target['started_at']]
            if job.setdefault('magnolia_field_generation',generation) != generation:
                return {'status':'catalog_generation_changed'}
            if save := save_progress.get():
                save()
        anchors = field_anchors(target)
        pending = pending_field_skus(target)
        if target_sku is not None:
            if target_sku not in anchors or target_sku not in target['ids']:
                return {'status':'magnolia_field_sku_unknown','target_sku':target_sku}
            if target_sku not in pending:
                return {'status':'magnolia_field_sku_already_checked','target_sku':target_sku,
                        'target_pending':False,**field_summary(target)}
            pending = [target_sku]
        status = 'field_audit_complete' if anchors else 'field_audit_unavailable'
        if not pending:
            return {'status':status,**field_summary(target)}
        pause = queue.source_retry_after('magnolia')
        if pause > time.time():
            return {'status':'backoff','retry_after':pause,**field_summary(target)}

        loop = asyncio.get_running_loop()
        next_request = 0
        fields_changed = False

        async def pace(_):
            nonlocal next_request
            await asyncio.sleep(max(0,next_request-loop.time()))
            next_request = loop.time()+REQUEST_INTERVAL

        def save_fields(sku, anchor, fields):
            nonlocal fields_changed
            _save(progress,target,sku,anchor,fields)
            fields_changed = True

        def report(status=None, **extra):
            if fields_changed and target['reused_fields']:
                clock = time.time()
                index = progress.magnolia_field_index(store.id,clock)
                target['reused_fields'] = reusable_category_fields(target,index,clock)
            summary = field_summary(target)
            if status is None:
                status = 'field_audit_pending' if summary['field_audit']['pending'] else 'field_audit_complete'
            if target_sku is not None:
                extra['target_sku'] = target_sku
                extra['target_pending'] = target_sku in pending_field_skus(target)
            return {'status':status,**extra,**summary}

        extra = {}
        try:
            request = SearchRequest.model_validate(row['request'])
            async with Magnolia(engine.transport).client() as client:
                client.event_hooks['request'].insert(0,pace)
                matches = [item for item in await read_directory(client,request) if same_branch(item,store)]
                if len(matches) != 1:
                    return report('context_unverified')
                region = await select_pickup(client,matches[0])
                for sku in pending[:limit]:
                    anchor = anchors[sku]
                    fields = target.get('sku_fields',{}).get(sku)
                    if fields is None or fields['detail_status']=='pending':
                        fields = await _detail(client,anchor,store,region)
                        save_fields(sku,anchor,fields)
                        if fields['detail_status']=='pending':
                            return report('field_audit_pending',stop_reason='category_detail_unavailable')
                    while _pending(fields):
                        position = fields['photo']['position']
                        urls = fields['photo_candidates']
                        try:
                            photo = await verify_photo(client,'magnolia',urls[position])
                        except httpx.TimeoutException:
                            photo = {'state':'unverified','checked_at':now()}
                        if photo['state']=='unverified':
                            save_fields(sku,anchor,dict(fields,retry_attempt_at=photo['checked_at']))
                            return report('field_audit_pending',stop_reason='photo_read_unverified')
                        if photo['state']!='working' and position+1<len(urls):
                            photo = {'state':'pending','position':position+1}
                        fields = dict(fields,photo=photo)
                        save_fields(sku,anchor,fields)
            status = None
        except BudgetExceeded:
            status, extra = 'field_audit_pending', {'stop_reason':'request_budget'}
        except GenerationChanged:
            return {'status':'catalog_generation_changed'}
        except httpx.HTTPStatusError as error:
            status, extra = category_http_failure(error,'category_detail_unavailable')
            if access_reason(error,'') in {'needs_login','http_forbidden','rate_limited'}:
                pause = max(time.time()+CURSOR_FAILURE_COOLDOWN,extra['read_failure'].get('retry_after',0))
                queue.pause_source('magnolia',pause)
                extra['retry_after'] = pause
        except httpx.RequestError:
            status = 'category_detail_unavailable'
        except ValueError:
            status = 'context_unverified'
        return report(status,**extra)
