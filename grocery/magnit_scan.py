"""Bounded, keyword-free native catalog paging; no claim of shelf completeness."""
import asyncio
import time
from collections import Counter
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

import httpx
from .models import SourceResult,Offer,now
from .providers import (Magnit, extract_nutrition, magnit_multibuy_badge, magnit_regular_price, magnit_stock,
                        magnit_various_manufacturers, store_model)
from .discounts import checkout_prices, price_is_current
from .live_product import parse_branch
from .market import canonical_text
from .normalize import assorted_product, clean, nutrition_energy_conflicts
from .budget import BudgetExceeded, current_budget
from .field_feedback import FieldFeedback
from .catalog_queue import CatalogQueue
from .catalog_progress import CatalogProgress
from .coverage_journal import CoverageJournal
from .deep_catalog import (CATEGORY_SCOPE, DETAIL_IDENTITY_REJECTIONS, NUTRITION_FIELDS, CatalogSnapshots, branch_matches,
                           detail_field_matches_variant, detail_needs_card_retry, kbju_complete,
                           latest_listing_rows, listing_variant_fingerprint, ordered_listing_variants, pending_gallery_urls,
                           price_matches_snapshot)
from .catalog_generations import CatalogGenerations, STRUCTURAL_FAILURES
from .magnit_backoff import record_publisher_pause
from .magnit_listing_fields import link_automatic_listing_fields
from .magnit_promotions import confirmed_detail_quantity_price, published_minimum_price
from .magnit_tree_evidence import complete_listing
from .offer_state import evidence_age, fresh_observation
from .product_media import gallery_urls, image_url, verified_photo, verify_photo
from .transport import NetworkBlocked

PAGE_SIZE=40
SORT = {'order':'asc','type':'price'}
SNAPSHOT_SORTS = {'price':SORT, 'popularity':{'order':'desc','type':'popularity'}}
CHANNEL = 'magnit_in_store'
UNVERSIONED_RESUME_SECONDS = 900
PHOTO_GALLERY_MAX_AGE_SECONDS = 24 * 60 * 60
MACRO_LABELS = {'белки', 'белок', 'белков', 'жиры', 'жир', 'жиров', 'углеводы', 'углеводов', 'ккал'}
MACRO_INTERVAL = re.compile(r'(\d+(?:[.,]\d+)?)\s*[-–—]\s*(\d+(?:[.,]\d+)?)(?:\s*(?:г|ккал))?', re.I)


async def read_category_menu(reader, store, store_type, snapshots=None):
    try:
        data = await reader.t.json('https://magnit.ru/webgate/v3/categories/store/' + store.id,
                                   params={'storetype':store_type,'catalogtype':'1'})
    except httpx.HTTPStatusError as error:
        record_publisher_pause(reader.t.runtime, error)
        raise
    roots = data.get('items') if isinstance(data, dict) else None
    if not isinstance(roots, list):
        raise ValueError('category_context_mismatch')
    pending = [(node, []) for node in roots]
    nodes = {}
    while pending:
        node, path = pending.pop()
        if not isinstance(node, dict) or str(node.get('catalogType')) != '1':
            raise ValueError('category_context_mismatch')
        ident, name = node.get('id'), node.get('name')
        title = clean(name) if isinstance(name, str) else ''
        if isinstance(ident, str) and ident.isascii() and ident.isdecimal():
            ident = int(ident)
        children = node.get('children')
        children = [] if children is None else children
        if type(ident) is not int or ident <= 0 or ident in nodes or not title or not isinstance(children, list):
            raise ValueError('category_context_mismatch')
        if path:
            nodes[path[-1]['id']]['child_ids'].append(ident)
        path = [*path, {'id':ident,'title':title}]
        nodes[ident] = {'id':ident,'title':title,'path':path,'child_ids':[]}
        pending.extend((child, path) for child in children)
    for node in nodes.values():
        node['child_ids'].sort()
    menu = {}
    if snapshots is not None and nodes:
        from .magnit_tree_evidence import record_menu

        observed_at = now()
        digest, first_observed_at = record_menu(
            snapshots, store.model_dump(), store_type, list(nodes.values()), observed_at)
        menu = {'menu_sha256':digest, 'menu_observed_at':observed_at,
                'menu_first_observed_at':first_observed_at}
    return nodes, menu


async def current_category(reader, store, store_type, category_id, snapshots=None):
    if type(category_id) is not int or category_id <= 0:
        raise ValueError('category_context_mismatch')
    nodes, menu = await read_category_menu(reader, store, store_type, snapshots)
    selected = nodes.get(category_id)
    if selected is None:
        raise ValueError('category_context_mismatch')
    return selected | menu


def category_echo(data, category):
    echo = data.get('category') if isinstance(data, dict) else None
    if (not isinstance(echo, dict) or type(echo.get('id')) is not int or echo['id'] != category['id']
            or not isinstance(echo.get('title'), str) or clean(echo['title']) != category['title']
            or echo.get('wasPredicted') is True
            or 'wasPredicted' in echo and type(echo['wasPredicted']) is not bool):
        raise ValueError('category_context_mismatch')
    return {'id':echo['id'],'title':clean(echo['title'])}


async def native_page(reader, store, store_type, offset, *, sort=SORT, limit=PAGE_SIZE, category=None):
    body = {
        'pagination':{'limit':limit,'offset':offset},'sort':sort,
        'includeAdultGoods':False,'storeCode':store.id,'storeType':store_type,'catalogType':'1'}
    if category is None:
        body['term'] = ''
    else:
        body['categories'] = [category['id']]
    try:
        data = await reader.post('/webgate/v2/goods/search', body)
    except httpx.HTTPStatusError as error:
        record_publisher_pause(reader.t.runtime, error)
        raise
    if category is not None:
        category_echo(data, category)
    return data


async def probe_empty_prefix(reader, store, store_type, offset, rows, total, sort, category=None, *, terminal=False):
    """Locate a missing prefix without treating its zero total as a catalog total."""
    expected = min(PAGE_SIZE, total - offset) if terminal else PAGE_SIZE
    missing = expected - len(rows)
    if not rows or missing <= 0:
        return None
    prefix = await native_page(reader, store, store_type, offset, sort=sort, limit=missing, category=category)
    p = prefix.get('pagination') if isinstance(prefix, dict) else None
    if (not isinstance(p, dict) or p.get('offset') != offset or p.get('limit') != missing
            or prefix.get('items') != [] or type(p.get('totalCount')) is not int
            or p['totalCount'] != 0 or p.get('hasMore') is not False
            or terminal and ('nextOffset' not in p or p['nextOffset'] is not None)):
        return None

    suffix = await native_page(reader, store, store_type, offset + missing, sort=sort, limit=len(rows), category=category)
    p = suffix.get('pagination') if isinstance(suffix, dict) else None
    if (not isinstance(p, dict) or p.get('limit') != len(rows)
            or p.get('totalCount') != total):
        return None
    if terminal:
        if p.get('hasMore') is not False or 'nextOffset' not in p or p['nextOffset'] is not None:
            return None
    elif p.get('nextOffset') != offset + PAGE_SIZE:
        return None
    try:
        anchored_rows, _, _ = validated_page(suffix, store.id, offset + missing, set())
    except ValueError:
        return None
    if [str(row['id']) for row in anchored_rows] != [str(row['id']) for row in rows]:
        return None
    return {'offset':offset, 'positions':missing, 'prefix_reported_total':0,
            'suffix_offset':offset + missing, 'suffix_rows':len(rows)}


def replay_variant_evidence(rows, saved_rows):
    """Keep SKU-only evidence for earlier rows whose name was unavailable."""
    observed = ordered_listing_variants(
        {'sku':str(row['id']),'name':row.get('name') if not row.get('isForAdults') else None} for row in rows)
    expected = ordered_listing_variants(saved_rows)
    if any(name and actual_name!=name for (_, name), (_, actual_name) in zip(expected,observed,strict=True)):
        raise ValueError('snapshot_boundary_changed')
    if observed==expected and (fingerprint := listing_variant_fingerprint(observed)):
        return {'ordered_variants_sha256':fingerprint}
    return {}


async def check_snapshot_boundary(reader, store, store_type, previous, offset, sort, category=None):
    if previous is None:
        raise ValueError('snapshot_boundary_missing')
    data = await native_page(reader, store, store_type, previous['offset'], sort=sort, category=category)
    rows, following, total = validated_page(data, store.id, previous['offset'], set())
    if data['pagination'].get('limit') != PAGE_SIZE:
        raise ValueError('page_context_mismatch')
    if total != previous['total']:
        raise ValueError('catalog_total_changed')
    if following != offset or [str(row['id']) for row in rows] != [row['sku'] for row in previous['rows']]:
        raise ValueError('snapshot_boundary_changed')
    return {'offset':previous['offset'], 'next_offset':offset, 'rows':len(rows), 'observed_at':now(),
            **replay_variant_evidence(rows,previous['rows'])}


async def confirm_prefix_transition(reader, store, store_type, previous, rows, total, sort, category=None):
    """Compare a short page and its neighbor with a single overlapping request."""
    probe = previous['empty_prefix_probe']
    missing = probe['positions']
    start = probe['suffix_offset']
    wanted = [row['sku'] for row in previous['rows']] + [str(row['id']) for row in rows[:missing]]
    evidence = {'source_offset':previous['offset'], 'offset':start, 'limit':PAGE_SIZE,
                'missing_prefix_positions':missing, 'observed_at':now(), 'status':'unconfirmed'}
    data = await native_page(reader, store, store_type, start, sort=sort, category=category)
    evidence['observed_at'] = now()
    actual, following, observed_total = validated_page(data, store.id, start, set())
    evidence.update(rows=len(actual), reported_total=observed_total)
    if (observed_total == total and following == start + PAGE_SIZE
            and data['pagination'].get('limit') == PAGE_SIZE
            and len(wanted) == PAGE_SIZE and [str(row['id']) for row in actual] == wanted):
        evidence['status'] = 'confirmed'
    return evidence


async def check_category_head(reader, store, store_type, category, saved_rows, total, sort):
    data = await native_page(reader, store, store_type, 0, sort=sort, category=category)
    rows, _, reported_total = validated_page(data, store.id, 0, set())
    ids = [str(row['id']) for row in rows]
    if data['pagination'].get('limit') != PAGE_SIZE or reported_total != total or ids != [row['sku'] for row in saved_rows]:
        raise ValueError('snapshot_boundary_changed')
    return {'category_id':category['id'],'total':total,'ordered_sku_ids':ids,'observed_at':now(),
            **replay_variant_evidence(rows,saved_rows)}


def snapshot_row(raw, store, store_type, observed_at=None):
    sku = str(raw['id'])
    result = parse_branch(raw,sku,store,store_type,observed_at=observed_at) if not raw.get('isForAdults') else {'status':'excluded_adult','offer':None}
    offer = result.get('offer')
    nutrition = (offer or {}).get('nutrition') or {}
    if offer:
        offer = {key:value for key,value in offer.items() if key not in {'observed_at','metrics'}}
    category = raw.get('categoryId')
    if category is None and isinstance(raw.get('category'),dict):
        category = raw['category'].get('id')
    quantity_price = published_minimum_price(raw) if result['status']=='quantity_required' else None
    published_gallery = gallery_urls(raw)
    photos = ([url for candidate in published_gallery if (url := image_url('magnit', candidate))]
              if result.get('product_name') and published_gallery and image_url('magnit', published_gallery[0]) else [])
    return {'sku':sku,'name':(offer or {}).get('name') or result.get('product_name'),
            **({'listing_photo_urls': list(dict.fromkeys(photos))[:10]} if photos else {}),
            **({'manufacturer_varies':True} if result.get('manufacturer_varies') else {}),
            'price_state':result['status'],'offer':offer,
            'availability':result.get('availability', 'unknown'),
            'stock_observed_at':result.get('stock_observed_at'),
            'stock_evidence':result.get('stock_evidence'),
            'known_nutrition':nutrition.get('basis') in {'100g','100ml'} and
                any(nutrition.get(k) is not None for k in ('kcal','protein','fat','carbs','fiber')),
            'category_ids':[str(category)] if isinstance(category,(int,str)) and str(category) else [],
            **({'published_quantity_price':quantity_price} if quantity_price else {})}


def ordinary_price_sample(raw_rows, snapshot_rows, selected, stamp):
    context = {'source':'magnit','channel':CHANNEL,'store':selected}
    for raw, row in zip(raw_rows,snapshot_rows,strict=True):
        if (not price_matches_snapshot(row,context) or row.get('manufacturer_varies')
                or assorted_product(row.get('name') or '') or (raw.get('promotion') or {}).get('isPromotion')):
            continue
        quote = row['offer']
        if (quote.get('price_audience') != 'public' or quote.get('cache_hit')
                or any(quote.get(key) for key in ('requires_loyalty','regular_price_rub','quantity_promotion',
                                                 'weight_promotion','price_condition','applied_min_quantity',
                                                 'bank_price_rub'))
                or not price_is_current(quote.get('price_valid_until'))):
            continue
        return Offer.model_validate(quote | {
            'observed_at':stamp, 'price_context_method':'native_store_listing',
            'evidence_urls':['https://magnit.ru/webgate/v2/goods/search'],
        })
    return None


def native_nutrition_observation(details):
    unreadable = {'native_nutrition_state': 'unreadable'}
    if details is not None and not isinstance(details, list):
        return unreadable
    blocks = [block for block in (details or ())
              if isinstance(block, dict) and block.get('type') == 'nutritionFactsType']
    if not blocks:
        if any(not isinstance(block, dict) or not isinstance(block.get('type'), str) for block in (details or ())):
            return unreadable
        return {'native_nutrition_state': 'not_published'}

    conflict = {'native_nutrition_state': 'conflicting', 'nutrition_blocks_conflict': True}
    labels = []
    for block in blocks:
        parsed = extract_nutrition(block)
        if parsed.basis not in {'100g', '100ml'}:
            continue
        if nutrition_energy_conflicts(parsed):
            return conflict
        parameters = block.get('parameters')
        if isinstance(parameters, list):
            for entry in parameters:
                if (isinstance(entry, dict) and clean(entry.get('name')).casefold() in MACRO_LABELS
                        and (bounds := MACRO_INTERVAL.fullmatch(clean(entry.get('value'))))
                        and float(bounds[1].replace(',', '.')) != float(bounds[2].replace(',', '.'))):
                    return conflict
        if any(getattr(parsed, field) is not None for field in (*NUTRITION_FIELDS, 'fiber')):
            labels.append(parsed.model_dump(exclude_none=True, exclude={'evidence'}))
    if not labels:
        return unreadable
    label = labels[0]
    if (any(field in label.get('ranges', {}) for field in NUTRITION_FIELDS)
            or any(other != label for other in labels[1:])):
        return conflict
    return {'native_nutrition_state': 'complete' if kbju_complete(label) else 'partial', 'nutrition': label}


def magnit_detail_observation(data, sku, listing_name, store, store_type):
    if not isinstance(data,dict):
        raise ValueError('catalog_schema_invalid')
    if (str(data.get('id')) != sku or str(data.get('storeCode')) != store.id
            or str(data.get('catalogType', '1')) != '1'):
        return {'state':'context_unverified'}
    page_url = data.get('pageUrl')
    if not isinstance(page_url,str):
        return {'state':'context_unverified'}
    page = urlsplit(page_url)
    query = parse_qs(page.query, keep_blank_values=True)
    if (page.scheme != 'https' or page.netloc != 'magnit.ru'
            or not re.fullmatch(r'/product/' + re.escape(sku) + r'(?:-[^/]+)?/?', page.path)
            or any(query.get(key) != [value] for key, value in
                   {'shopCode':store.id,'shopType':store_type,'catalogType':'1'}.items())):
        return {'state':'context_unverified'}
    if data.get('isForAdults') is True:
        return {'state':'excluded_adult'}
    if canonical_text(clean(data.get('name'))) != canonical_text(clean(listing_name)):
        return {'state':'variant_unverified'}

    categories = data.get('categories')
    ids = sorted({str(value) for value in categories if type(value) is int and value > 0}) if isinstance(categories,list) else []
    evidence = {'state':'verified','verified_name':clean(data['name']),'category_ids':ids,'nutrition':None}
    _, availability = magnit_stock(data)
    if availability in {'confirmed','unavailable'}:
        evidence['stock_observation'] = {'availability':'available' if availability=='confirmed' else availability,
                                         'evidence':'magnit_exact_pdp'}
    if magnit_various_manufacturers(data):
        evidence['manufacturer_varies'] = True
    elif not assorted_product(listing_name):
        evidence.update(native_nutrition_observation(data.get('details')))
    return evidence


def saved_photo_gallery(detail, listing_name):
    gallery = detail.get('photo_gallery')
    if not isinstance(gallery,dict):
        return None
    stamp = gallery.get('observed_at')
    name = detail.get('verified_name')
    if (stamp!=detail.get('name_observed_at') or not fresh_observation(stamp,max_age=PHOTO_GALLERY_MAX_AGE_SECONDS)
            or not detail_field_matches_variant(detail,stamp)
            or not isinstance(name,str) or canonical_text(name)!=canonical_text(listing_name)):
        return None
    urls = gallery.get('urls')
    if isinstance(urls,list) and urls and all(image_url('magnit',url) for url in urls):
        return gallery
    return None


async def read_gallery_photo(transport, urls, deadline, *, reuse=False, not_before=None):
    if not urls:
        return {'state':'not_disclosed','checked_at':now()}, None
    cache = getattr(transport, 'magnit_photo_cache', None)
    budget = current_budget.get()
    photo = {'state':'unverified','checked_at':now()}
    for index, url in enumerate(urls):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return gallery_budget_checkpoint(urls[index:]), 'budget'
        if reuse and cache is not None and (saved := cache.lookup(url, not_before=not_before)):
            return saved, None
        if budget and not budget.remaining():
            return gallery_budget_checkpoint(urls[index:]), 'budget'
        try:
            photo = await asyncio.wait_for(verify_photo(transport.http,'magnit',url),remaining)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            photo = {'state':'not_found' if status in {404,410} else 'unverified','checked_at':now()}
            if status in {401,403,407,429,451,503} or 'Retry-After' in error.response.headers:
                if cache is not None:
                    cache.discard(url)
                reason = 'Retry-After' if 'Retry-After' in error.response.headers else f'HTTP {status}'
                return photo, reason
        except BudgetExceeded:
            return gallery_budget_checkpoint(urls[index:]), 'BudgetExceeded'
        except (NetworkBlocked, httpx.TimeoutException, asyncio.TimeoutError) as error:
            if cache is not None:
                cache.discard(url)
            return {'state':'unverified','checked_at':now()}, type(error).__name__
        except httpx.TransportError:
            photo = {'state':'unverified','checked_at':now()}
        if photo['state'] == 'working':
            if cache is not None:
                cache.remember(url, photo)
            break
        if cache is not None:
            cache.discard(url)
    return photo, None


def gallery_budget_checkpoint(remaining_urls):
    return {'state':'unverified','checked_at':now(),'resume_reason':'local_budget',
            'remaining_gallery_urls':list(remaining_urls)}


async def verify_snapshot_gallery_position(reader, snapshots, ident, target, gallery, deadline):
    result = {'sku':target.sku,'position':target.position,'stored':False}
    urls = (gallery or {}).get('urls', ())
    if len(urls) < target.position:
        return result | {'state':'position_not_published'}, None
    url = urls[target.position-1]
    photo, stop = await read_gallery_photo(reader.t,[url],deadline)
    stored = photo['state']!='unverified' and snapshots.record_gallery_photo(
        ident,target.sku,gallery,photo,gallery_url=url)
    state = 'context_changed' if photo['state']=='working' and not stored else photo['state']
    return result | photo | {'state':state,'stored':stored}, stop


def checked_gallery_photo(detail, gallery, url):
    observed = (detail.get('photo_gallery_observations') or {}).get(url) or {}
    primary = detail.get('photo_observation') or {}
    if primary.get('url') == url and primary.get('checked_at','') > observed.get('checked_at',''):
        observed = primary
    stamp = observed.get('checked_at')
    if (not fresh_observation(stamp,max_age=PHOTO_GALLERY_MAX_AGE_SECONDS)
            or stamp < gallery['observed_at'] or not detail_field_matches_variant(detail,stamp)):
        return None
    if observed.get('state') in {'not_found','invalid_image'}:
        return {'state':observed['state'],'checked_at':stamp}
    return verified_photo('magnit',observed)


def gallery_batch_readout(results, pending, stop, **snapshot):
    return {'status':'partial' if stop else 'complete','source':'magnit','scope':'published_catalog_detail_evidence',
            'gallery_photos':results,'pending_gallery_photos':[entry.model_dump() for entry in pending],
            'details_attempted':0,'stop_reason':stop,**snapshot}


async def scan_saved_gallery_batch(reader, snapshots, generations, ident, targets, deadline):
    listings = latest_listing_rows(snapshots.pages(ident))
    details = {sku:snapshots.details(ident,sku).get(sku,{}) for sku in {target.sku for target in targets}}
    results = []
    pending = []
    stop = None
    for index, target in enumerate(targets):
        response = target.model_dump() | {'stored':False}
        _, listing = listings.get(target.sku,(None,{}))
        name = listing.get('name')
        if not name or listing.get('price_state') == 'excluded_adult' or assorted_product(name):
            results.append(response | {'state':'gallery_sku_not_eligible_in_snapshot'})
            continue
        detail = details[target.sku]
        gallery = saved_photo_gallery(detail,name) if detail.get('last_attempt_state') == 'verified' else None
        if gallery is None:
            results.append(response | {'state':'gallery_not_verified'})
            continue
        urls = gallery['urls']
        if (len(urls) >= target.position
                and (photo := checked_gallery_photo(detail,gallery,urls[target.position-1]))):
            results.append(response | photo | {'already_checked':True})
            continue
        response, stop = await verify_snapshot_gallery_position(reader,snapshots,ident,target,gallery,deadline)
        results.append(response)
        if stop:
            pending = targets[index:]
            break
    return gallery_batch_readout(results,pending,stop,snapshot=snapshots.manifest(ident) | generations.status(ident))


async def enrich_snapshot(reader, snapshots, generations, ident, store, store_type, request, deadline):
    attempted = 0
    stop = None
    verify_photos = getattr(request,'snapshot_verify_photos',False)
    automatic = getattr(request,'snapshot_automatic_details',False)
    target = getattr(request,'snapshot_gallery_photo',None)
    target_result = None
    scheduled_retries = ()
    if target:
        listing = snapshots.latest_listing(ident,target.sku)
        if (not listing or listing[1]['price_state']=='excluded_adult' or not listing[1].get('name')
                or assorted_product(listing[1]['name'])):
            return {'status':'error','source':'magnit','stop_reason':'gallery_sku_not_eligible_in_snapshot'}
        candidates = {target.sku:listing[1]['name']}
        quantity_skus = set()
        saved_details = snapshots.details(ident,target.sku)
    else:
        quantity_skus = {row['sku'] for page in snapshots.pages(ident) for row in page['rows']
                         if row['price_state'] == 'quantity_required'}
        saved_details = snapshots.details(ident) if verify_photos else {}
        if automatic:
            from .magnit_field_jobs import scheduled_card_candidates

            candidates, scheduled_retries = await asyncio.to_thread(scheduled_card_candidates,snapshots,ident)
        else:
            candidates = snapshots.detail_candidates(ident, retry=request.snapshot_retry_details,
                                                     verify_photos=verify_photos, quantity_skus=quantity_skus)
            if request.snapshot_quantity_prices_only:
                candidates = {sku:name for sku,name in candidates.items() if sku in quantity_skus}
            if not request.snapshot_retry_details:
                from .magnit_listing_fields import prioritize_listing_details

                candidates = prioritize_listing_details(snapshots, ident, candidates, quantity_skus, verify_photos)
    quantity_to_check = {sku for sku in quantity_skus if request.snapshot_retry_details
                         or not saved_details.get(sku,{}).get('conditional_price_checked_at')}
    eligible = ((sku,name) for sku, name in candidates.items()
                if re.fullmatch(r'[0-9]{2,14}',sku))
    for sku, name in islice(eligible,1 if target else request.snapshot_detail_limit):
        assorted = assorted_product(name)
        budget = current_budget.get()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (budget and not budget.remaining()):
            stop = 'budget'
            break
        detail = saved_details.get(sku)
        identity = ((detail or {}).get('last_conflicts') or {}).get('identity')
        matched_at = (identity or {}).get('matched_again_at')
        reuse_photo = not request.snapshot_retry_details
        check_quantity = sku in quantity_to_check
        if (detail and not assorted and not check_quantity and sku not in scheduled_retries
                and not (request.snapshot_retry_details and detail_needs_card_retry(detail))):
            gallery = saved_photo_gallery(detail,name)
            if (target and gallery and len(gallery['urls'])>=target.position
                    and detail.get('last_attempt_state')=='verified'):
                target_result, stop = await verify_snapshot_gallery_position(
                    reader,snapshots,ident,target,gallery,deadline)
                break
            if gallery and not target:
                urls = pending_gallery_urls(detail) or gallery['urls'][:2]
                photo, stop = await read_gallery_photo(reader.t,urls,deadline,
                                                     reuse=reuse_photo,not_before=matched_at)
                snapshots.record_gallery_photo(ident,sku,gallery,photo)
                attempted += 1
                if stop:
                    break
                continue
        endpoint = f'https://magnit.ru/webgate/v2/goods/{sku}/stores/{store.id}'
        params = {'storetype':store_type,'catalogtype':'1'}
        try:
            data = await asyncio.wait_for(reader.t.json(endpoint,params=params),remaining)
            evidence = magnit_detail_observation(data,sku,name,store,store_type)
            if target and evidence['state']=='verified':
                evidence = {key:evidence[key] for key in ('state','verified_name','manufacturer_varies')
                            if key in evidence}
            if sku in quantity_skus and evidence['state'] == 'verified':
                available = evidence.get('stock_observation', {}).get('availability') != 'unavailable'
                evidence['conditional_price_observation'] = confirmed_detail_quantity_price(data) if available else None
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in {404,410}:
                evidence = {'state':'card_not_found'}
            else:
                stop = f'HTTP {status}'
                if status in {401,403,407,429,451,503} or 'Retry-After' in error.response.headers:
                    record_publisher_pause(Path(snapshots.path).parent,error)
                    break
                evidence = {'state':'card_read_failed','last_failure_reason':stop}
        except ValueError:
            evidence = {'state':'card_schema_unverified'}
        except (NetworkBlocked, BudgetExceeded) as error:
            stop = type(error).__name__
            break
        except (httpx.TransportError, asyncio.TimeoutError) as error:
            stop = type(error).__name__
            evidence = {'state':'card_read_failed','last_failure_reason':stop}
        stamp = now()
        urls = []
        if evidence['state']=='verified' and not assorted and isinstance(data.get('gallery'),list):
            urls = list(dict.fromkeys(url for candidate in gallery_urls(data)
                                     if (url:=image_url('magnit',candidate))))
            evidence['photo_gallery'] = {'urls':urls,'observed_at':stamp}
        if verify_photos and not assorted:
            photo = {'state':'unverified','checked_at':stamp}
            if evidence['state'] == 'verified':
                if (identity and not matched_at
                        or (detail or {}).get('last_attempt_state') in DETAIL_IDENTITY_REJECTIONS):
                    matched_at = stamp
                photo, stop = await read_gallery_photo(reader.t,urls[:2],deadline,
                                                     reuse=reuse_photo,not_before=matched_at)
            evidence['photo_observation'] = photo
        snapshots.record_detail(ident,sku,dict(evidence,source_url=endpoint+'?storetype='+store_type+'&catalogtype=1'),stamp)
        attempted += 1
        if target and not stop and evidence['state']=='verified':
            target_result, stop = await verify_snapshot_gallery_position(
                reader,snapshots,ident,target,evidence.get('photo_gallery'),deadline)
        elif target:
            target_result = {'sku':sku,'position':target.position,'state':evidence['state'],'stored':False}
        if stop:
            break
    return {'status':'partial' if stop else 'complete','source':'magnit','scope':'published_catalog_detail_evidence',
            'snapshot':snapshots.manifest(ident) | generations.status(ident),
            **({'gallery_photo':target_result} if target_result else {}),
            'details_attempted':attempted,'stop_reason':stop}


async def scan_snapshot(reader, depth, request, candidates, deadline, *, observed_menu=None):
    if len(candidates) != 1:
        return {'status':'error','stop_reason':'branch_context_unverified','source':'magnit'}
    store, store_type = candidates[0]
    snapshots = CatalogSnapshots(depth.path)
    generations = CatalogGenerations(snapshots)
    selected = store.model_dump()
    ident = request.snapshot_id
    offset = request.page_offset
    sort = SNAPSHOT_SORTS[request.snapshot_sort]
    category_id = getattr(request, 'snapshot_category_id', None)
    category, context = None, None
    menu = {}
    seen = set()
    verify_boundary = False
    previous = None
    if ident:
        try:
            context = snapshots.context(ident)
            if (context['source']!='magnit' or not branch_matches(context['store'],selected)
                    or context['channel']!=CHANNEL or context['sort']!=sort):
                raise ValueError('snapshot_context_changed')
            expected_scope = CATEGORY_SCOPE if category_id is not None else 'published_catalog'
            saved_category = context.get('category')
            if (context.get('scope') != expected_scope or category_id is None and saved_category is not None
                    or category_id is not None and (not isinstance(saved_category, dict)
                                                   or saved_category.get('id') != category_id)):
                raise ValueError('snapshot_context_changed')
        except ValueError as error:
            return {'status':'error','stop_reason':str(error),'source':'magnit'}
    if category_id is not None:
        try:
            budget = current_budget.get()
            remaining = deadline - time.monotonic()
            if remaining <= 0 or budget and not budget.remaining():
                return {'status':'complete','stop_reason':'budget','source':'magnit'}
            if observed_menu is None:
                category = await asyncio.wait_for(current_category(reader,store,store_type,category_id,snapshots),remaining)
                menu = {key:category.pop(key) for key in ('menu_sha256','menu_observed_at','menu_first_observed_at')
                        if key in category}
            else:
                nodes, menu = observed_menu
                category = nodes[category_id].copy()
            if context is not None:
                previous_category = context['category']
                if (any(previous_category.get(key) != category[key] for key in ('id','title','path'))
                        or 'child_ids' in previous_category and previous_category['child_ids'] != category['child_ids']):
                    raise ValueError('snapshot_context_changed')
                if 'child_ids' not in previous_category:
                    category = {key:value for key,value in category.items() if key != 'child_ids'}
        except (httpx.HTTPError, BudgetExceeded, NetworkBlocked, asyncio.TimeoutError, ValueError) as error:
            reason = str(error) if isinstance(error,ValueError) else type(error).__name__
            if request.snapshot_gallery_batch and isinstance(error,httpx.HTTPStatusError):
                reason = f'HTTP {error.response.status_code}'
            return {'status':'error','stop_reason':reason,'source':'magnit'}
    if ident:
        try:
            if request.snapshot_gallery_batch:
                return await scan_saved_gallery_batch(reader,snapshots,generations,ident,
                                                      request.snapshot_gallery_batch,deadline)
            if request.snapshot_automatic_details:
                from .magnit_field_jobs import current_field_checkpoint

                if not await asyncio.to_thread(current_field_checkpoint,snapshots,selected,category,menu,ident):
                    raise ValueError('field_snapshot_no_longer_current')
                await asyncio.to_thread(link_automatic_listing_fields,snapshots,ident,datetime.now(timezone.utc))
            if request.snapshot_detail_limit or getattr(request,'snapshot_gallery_photo',None):
                return await enrich_snapshot(reader,snapshots,generations,ident,store,store_type,request,deadline)
            if category is not None and context.get('menu_sha256') and any(
                context.get(key) != menu.get(key) for key in ('menu_sha256', 'menu_first_observed_at')
            ):
                raise ValueError('snapshot_menu_epoch_changed')
            manifest = snapshots.manifest(ident)
            publication = generations.status(ident)
            decision = publication['snapshot_decision']
            if decision:
                return {'status':'complete','source':'magnit','snapshot':manifest | publication,
                        'stop_reason':decision['reason']}
            age = evidence_age(context['started_at'])
            if not context['source_revision'] and (age is None or not 0 <= age <= UNVERSIONED_RESUME_SECONDS):
                reason = 'unversioned_continuation_expired'
                generations.finish_snapshot(ident, reason)
                return {'status':'complete','source':'magnit','snapshot':manifest | generations.status(ident),
                        'stop_reason':reason}
            reported_total = manifest['reported_total']
            next_offset = manifest['next_unread_offset']
            if offset != next_offset:
                saved = snapshots.page(ident, offset)
                if (saved and next_offset is not None
                        and (saved['next_offset'] == next_offset or len(saved['rows']) == PAGE_SIZE)):
                    offset = next_offset
                else:
                    return {'status':'complete','source':'magnit','snapshot':manifest | publication,
                            'stop_reason':'no_unread_window_at_cursor'}
            pages = snapshots.pages(ident)
            seen.update(row['sku'] for page in pages for row in page['rows'])
            verify_boundary = offset > 0 and not context['source_revision']
            if verify_boundary:
                previous = next((page for page in pages if page['offset'] == offset - PAGE_SIZE), None)
        except ValueError as error:
            return {'status':'error','stop_reason':str(error),'source':'magnit'}
    else:
        options = {'category':category, 'scope':CATEGORY_SCOPE, **menu} if category is not None else {}
        ident = snapshots.start('magnit',selected,CHANNEL,sort,PAGE_SIZE,**options)
        reported_total = None
    error = None
    resume_boundary = None
    if verify_boundary:
        budget = current_budget.get()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (budget and budget.remaining() < 2):
            error = 'budget'
        else:
            try:
                resume_boundary = await asyncio.wait_for(
                    check_snapshot_boundary(reader, store, store_type, previous, offset, sort, category), remaining)
            except (httpx.HTTPError, BudgetExceeded, NetworkBlocked, asyncio.TimeoutError, ValueError) as exc:
                error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    probed = False
    checked_prefix_transition = False
    prior_page = previous
    witness = None
    for _ in range(request.max_pages):
        if error:
            break
        budget = current_budget.get()
        if time.monotonic() >= deadline or (budget and budget.exhausted):
            error = 'budget'
            break
        try:
            data = await asyncio.wait_for(native_page(reader,store,store_type,offset,sort=sort,category=category),
                                          max(.1,deadline-time.monotonic()))
            rows, following, total = validated_page(data,store.id,offset,seen)
            if reported_total is not None and total != reported_total:
                raise ValueError('catalog_total_changed')
            reported_total = total
            stamp = now()
            probe = None
            transition = None
            short_category_tail = (category is not None and following is None
                                   and 0 < len(rows) < min(PAGE_SIZE,total-offset))
            if (not probed and (following == offset + PAGE_SIZE and 0 < len(rows) < PAGE_SIZE or short_category_tail)
                    and (not budget or budget.remaining() >= 2) and deadline - time.monotonic() >= 2):
                probed = True
                try:
                    probe = await asyncio.wait_for(probe_empty_prefix(reader, store, store_type, offset, rows, total, sort, category,
                                                                      terminal=short_category_tail),
                                                   deadline-time.monotonic())
                    if probe:
                        probe['source_next_offset'] = data['pagination'].get('nextOffset')
                except (httpx.HTTPError, BudgetExceeded, NetworkBlocked, asyncio.TimeoutError, ValueError) as exc:
                    error = type(exc).__name__
            if (not error and not checked_prefix_transition and prior_page and prior_page.get('empty_prefix_probe')
                    and prior_page['next_offset'] == offset and len(rows) == min(PAGE_SIZE,total-offset)
                    and offset + prior_page['empty_prefix_probe']['positions'] < total
                    and (not budget or budget.remaining()) and deadline - time.monotonic() >= 1):
                checked_prefix_transition = True
                try:
                    transition = await asyncio.wait_for(
                        confirm_prefix_transition(reader,store,store_type,prior_page,rows,total,sort,category),
                        deadline-time.monotonic())
                except (httpx.HTTPError, BudgetExceeded, NetworkBlocked, asyncio.TimeoutError, ValueError) as exc:
                    error = str(exc) if isinstance(exc,ValueError) else type(exc).__name__
                else:
                    if transition['reported_total'] != total:
                        error = 'catalog_total_changed'
                    elif transition['status'] != 'confirmed':
                        error = 'snapshot_boundary_changed'
            snapshot_rows = [snapshot_row(row,store,store_type,stamp) for row in rows]
            category_options = {}
            if category is not None:
                category_options['category_echo'] = category_echo(data,category)
                complete_tail = not error and following is None and len(seen)+len(rows) == total
                if complete_tail and all(len(page['rows']) == min(PAGE_SIZE,total-page['offset'])
                                         for page in snapshots.pages(ident)):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or budget and not budget.remaining():
                        error = 'budget'
                        break
                    saved_head = snapshots.page(ident,0)
                    head_rows = saved_head['rows'] if saved_head else snapshot_rows
                    category_options['category_head_replay'] = await asyncio.wait_for(
                        check_category_head(reader,store,store_type,category,head_rows,total,sort),remaining)
            accepted = snapshots.record(ident,store=selected,channel=CHANNEL,offset=offset,total=total,
                                        next_offset=following,rows=snapshot_rows,observed_at=stamp,
                                        empty_prefix_probe=probe,resume_boundary=resume_boundary,
                                        prefix_transition=transition,**category_options)
            if accepted and not error and (sample := ordinary_price_sample(rows,snapshot_rows,selected,stamp)):
                witness = sample
            prior_page = {'offset':offset,'next_offset':following,'rows':snapshot_rows,'empty_prefix_probe':probe}
            resume_boundary = None
            seen.update(str(row['id']) for row in rows)
            if error or following is None:
                break
            offset = following
        except Exception as exc:
            error = str(exc) if isinstance(exc,ValueError) else type(exc).__name__
            break
    manifest = snapshots.manifest(ident)
    if manifest['reached_tail'] or error in STRUCTURAL_FAILURES:
        generations.finish_snapshot(ident, error)
    publication = generations.status(ident)
    # Batch scans link fields after reconfirming the menu for the whole batch.
    if category is None:
        decision = publication['snapshot_decision'] or {}
        can_link_fields = manifest['reached_tail'] and decision.get('status') != 'quarantined'
    else:
        can_link_fields = complete_listing(manifest | publication)
    if observed_menu is None and error is None and can_link_fields:
        if await asyncio.to_thread(
            link_automatic_listing_fields, snapshots, ident, datetime.now(timezone.utc)
        ):
            manifest = snapshots.manifest(ident)
    if witness:
        scope = CATEGORY_SCOPE if category is not None else 'published_catalog'
        query = category['title'] if category is not None else 'Адресный каталог Магнита'
        result = SourceResult(source='magnit',status='partial',observed_at=witness.observed_at,
                              stores=[store],offers=[witness],truncated=True,
                              browser_evidence={'catalog_channel':CHANNEL,'scope':scope})
        try:
            CoverageJournal(depth.path.parent).record(request.model_copy(update={'query':query}),result)
        except (OSError, sqlite3.Error):
            # The verified window stays available with its original price timestamp.
            if error is None:
                error = 'price_projection_failed'
    return {'status':'complete','source':'magnit',
            'scope':'published_product_category_evidence' if category is not None else 'published_catalog_evidence',
            'snapshot':manifest | publication,'stop_reason':error}


def validated_page(data,store_id,offset,seen):
    if not isinstance(data, dict) or not isinstance(data.get('pagination'), dict):
        raise ValueError('catalog_schema_invalid')
    rows=data.get('items');p=data['pagination']
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('catalog_schema_invalid')
    if len(rows)>PAGE_SIZE or p.get('offset')!=offset:
        raise ValueError('page_context_mismatch')
    ids=[str(r.get('id') or '') for r in rows]
    if any(not i.isdigit() for i in ids) or any(str(r.get('storeCode'))!=store_id for r in rows):
        raise ValueError('store_context_mismatch')
    if any(str(r.get('catalogType'))!='1' for r in rows):raise ValueError('catalog_mode_mismatch')
    if len(ids)!=len(set(ids)) or set(ids)&seen:raise ValueError('repeated_page')
    has_more = p.get('hasMore')
    next_offset = p.get('nextOffset')
    if not isinstance(has_more, bool) or (not has_more and next_offset is not None):
        raise ValueError('invalid_continuation')
    total = p.get('totalCount')
    if type(total) is not int or total < offset + len(rows):
        raise ValueError('invalid_total')
    fixed_window = p.get('limit') == PAGE_SIZE and offset % PAGE_SIZE == 0
    if has_more:
        if not rows or type(next_offset) is not int:
            raise ValueError('invalid_continuation')
        # Some store feeds return fewer rows than the requested window and
        # add the difference to nextOffset. Resume at the adjacent window
        # instead. Any unreturned rows remain visible as a coverage gap.
        skipped = PAGE_SIZE - len(rows)
        if fixed_window and skipped and next_offset == offset + PAGE_SIZE + skipped and offset + PAGE_SIZE < total:
            next_offset = offset + PAGE_SIZE
        elif next_offset != offset + len(rows):
            raise ValueError('invalid_continuation')
    elif offset+len(rows)<total and not (fixed_window and total<=offset+PAGE_SIZE):
        raise ValueError('incomplete_tail')
    return rows,next_offset,total


def active_promotion(row):
    return (row.get('promotion') or {}).get('isPromotion') is True and magnit_regular_price(row) is not None


async def scan_magnit(engine,request):
    from .promotion_scan import save_report
    reader=Magnit(engine.transport);deadline=time.monotonic()+request.budget_seconds-3
    reader.browser_fallback = False
    offers=[];checks=[];stores=[];stop=None;next_store=request.store_offset
    runtime = engine.transport.runtime
    depth = CatalogProgress(runtime)
    queue = CatalogQueue(runtime)
    async with engine.search_lock:
        retry_after = queue.source_retry_after('magnit')
        category_batch = bool(request.snapshot_category_batch or request.snapshot_next_categories)
        if category_batch or request.snapshot_gallery_batch:
            from .magnit_category_batch import batch_paused, batch_readout, scan_category_batch

            if retry_after > time.time() or batch_paused(runtime, request.store_ids[0]):
                if request.snapshot_gallery_batch:
                    return gallery_batch_readout([],request.snapshot_gallery_batch,'source_paused')
                return batch_readout(request,'source_paused') | {'retry_after':retry_after}
        elif retry_after > time.time():
            return {'source':'magnit','status':'partial','stop_reason':'source_paused','retry_after':retry_after}
        try:
            raw,locator_partial=await reader.store_payload(request)
        except (httpx.HTTPError, BudgetExceeded, NetworkBlocked, asyncio.TimeoutError) as error:
            if isinstance(error,httpx.HTTPStatusError):
                record_publisher_pause(runtime,error)
            reason = f'HTTP {error.response.status_code}' if isinstance(error,httpx.HTTPStatusError) else type(error).__name__
            if request.snapshot_gallery_batch:
                return gallery_batch_readout([],request.snapshot_gallery_batch,reason)
            if request.snapshot_next_categories:
                return batch_readout(request,reason) | {'retry_after':queue.source_retry_after('magnit')}
            raise
        candidates={}
        for r in raw:
            code=str((r.get('externalId') or {}).get('storeCode') or '');st=reader.OFFLINE_TYPES.get(r.get('storeTypeV2'))
            pos=r.get('coordinates') or {}
            if not code or not st or request.store_ids and code not in request.store_ids:continue
            store=store_model(code,reader.FORMAT_NAMES.get(r.get('storeTypeV2'),'Магнит'),r.get('address'),pos.get('latitude'),pos.get('longitude'),request)
            if store.distance_m is not None and store.distance_m<=request.location.radius_m:candidates[code]=(store,st)
        candidates=sorted(candidates.values(),key=lambda x:(x[0].distance_m,x[0].id))
        if category_batch:
            result = await scan_category_batch(reader,depth,request,candidates,deadline)
            retry_after = queue.source_retry_after('magnit')
            if retry_after > time.time():
                result['retry_after'] = retry_after
            return result
        if request.record_snapshot:
            result = await scan_snapshot(reader,depth,request,candidates,deadline)
            if request.snapshot_gallery_batch and 'gallery_photos' not in result:
                early = gallery_batch_readout([],request.snapshot_gallery_batch,result['stop_reason'])
                return result | early
            return result
        paused_stores = set(request.skip_store_ids)
        for index,(store,st) in enumerate(candidates[request.store_offset:],request.store_offset):
            if len(checks) >= request.max_stores:
                break
            if store.id in paused_stores:
                next_store = index + 1
                continue
            if time.monotonic()>=deadline:stop='budget';break
            branch_started=time.monotonic();offset=request.page_offset;seen=set();counts=Counter();pages=0;total=None;error=None;completed=False
            saved = depth.saved_boundary('magnit',store.model_dump(),'magnit_in_store','',offset) if offset else None
            prior = set(saved['ids']) if saved else set()
            reported_total = saved.get('total') if saved else None
            gaps = []
            for _ in range(request.max_pages):
                budget=current_budget.get()
                if time.monotonic()>=deadline or budget and budget.exhausted:stop='budget';break
                try:
                    data=await asyncio.wait_for(native_page(reader,store,st,offset),max(.1,deadline-time.monotonic()))
                    rows,nxt,new_total=validated_page(data,store.id,offset,prior|seen)
                    if reported_total is not None and new_total!=reported_total:
                        raise ValueError('catalog_total_changed')
                    reported_total=total=new_total
                    seen.update(str(r['id']) for r in rows);pages+=1
                    unreturned=(nxt if nxt is not None else total)-offset-len(rows)
                    counts['unreturned_rows']+=unreturned
                    if unreturned:
                        gaps.append({'offset':offset,'returned':len(rows),'unreturned':unreturned})
                    bundle_reads = 0
                    for r in rows:
                        counts['catalog_rows_read']+=1
                        if r.get('isForAdults'):counts['adult_rows_excluded']+=1;continue
                        verified_bundle = None
                        sku = str(r['id'])
                        if magnit_multibuy_badge(r):
                            if bundle_reads >= 3 or time.monotonic() >= deadline or (budget and budget.exhausted):
                                counts['multibuy_needs_detail']+=1
                                continue
                            bundle_reads += 1
                            try:
                                url = f'https://magnit.ru/webgate/v2/goods/{sku}/stores/{store.id}'
                                detail = await asyncio.wait_for(engine.transport.json(url,
                                    params={'storetype':st,'catalogtype':'1'}), max(.1,deadline-time.monotonic()))
                                detail_offer = parse_branch(detail,sku,store,st)['offer']
                                if detail_offer:
                                    verified_bundle = Offer.model_validate(detail_offer).quantity_promotion
                            except (TimeoutError, ValueError):
                                pass
                            except httpx.HTTPStatusError as exc:
                                record_publisher_pause(runtime,exc)
                                if queue.source_retry_after('magnit') > time.time():
                                    raise
                                counts['multibuy_detail_failed']+=1
                                continue
                            except Exception:
                                counts['multibuy_detail_failed']+=1
                                continue
                            if verified_bundle is None:
                                counts['multibuy_unverified']+=1
                                continue
                        elif not active_promotion(r):
                            counts['without_active_discount']+=1
                            continue
                        parsed=parse_branch(r,sku,store,st,verified_bundle=verified_bundle)
                        if not parsed['offer']:counts[parsed['status']]+=1;continue
                        o=Offer.model_validate(parsed['offer'])
                        listing = ['https://magnit.ru/webgate/v2/goods/search']
                        o.evidence_urls = listing + o.evidence_urls if verified_bundle else listing
                        o.price_context_method='native_store_listing'
                        o.metrics['catalog_read']={'offset':offset,'query':'','detail_checked':verified_bundle is not None,'store_type':st}
                        o.warnings.append('Цена списка каталога конкретного филиала; перед прогулкой нужна точечная проверка карточки. Наличие на полке не проверено.')
                        offers.append(o);counts['priced_discounts']+=1
                        if (checkout_prices(parsed['offer'],1)['best_discount_percent'] or 0)>=50:
                            counts['discounts_50_plus']+=1
                    if nxt is None:completed=True;offset=None;break
                    offset=nxt
                except Exception as exc:
                    error=str(exc) if isinstance(exc,ValueError) else type(exc).__name__;break
            if queue.source_retry_after('magnit') > time.time():
                stop = 'source_paused'
            pass_state=depth.record('magnit',store.model_dump(),'magnit_in_store','',seen,offset=request.page_offset,next_offset=offset,total=total,complete=completed,error=error,elapsed=time.monotonic()-branch_started,pages_read=pages,page_gaps=gaps)
            scan={'complete':pass_state['complete'],'tail_complete':completed,'next_offset':offset,
                  'start_offset':request.page_offset,'pages_read':pages,'catalog_total_reported':total,
                  'unique_rows_read':len(seen),'stop_reason':error,'read_counts':dict(counts)}
            if gaps:scan['incomplete_windows']=gaps
            checks.append({'store_id':store.id,'address':store.address,'state':'offers' if counts['priced_discounts'] else 'read_no_discounts' if pages else 'unavailable',
                           'sales_channel':'magnit_in_store','observed_at':now(),'scan':scan})
            stores.append(store);next_store=index+1
            if stop:break
        feedback=FieldFeedback(engine.transport.runtime);feedback.decorate(offers)
        result=SourceResult(source='magnit',status='partial' if any(c['scan']['pages_read'] for c in checks) else 'error',
            offers=offers,stores=stores,read_method='api',truncated=True,
            browser_evidence={'scope':'native_catalog_pages','branches':checks},
            message='Все категории без поисковых слов, ограниченный диапазон страниц. Полнота физического ассортимента и остаток не подтверждены.')
        engine.coverage_journal.record(request,result);engine.price_history.record(request,result)
    report={'status':'complete','source':'magnit','sales_channel':'magnit_in_store','scope':'native_catalog_pages',
            'full_assortment':False,'full_market':False,'known_branches':len(candidates),'branches_checked':sum(c['scan']['pages_read']>0 for c in checks),
            'completed_promotion_feeds':sum(c['scan']['complete'] for c in checks),'payable_offers':len(offers),
            'branches':checks,'offers':[o.model_dump() for o in offers],'next_store_offset':next_store if next_store<len(candidates) else None,
            'stop_reason':stop,'locator_partial':locator_partial,'observed_at':now()}
    save_report(engine.transport.runtime,'magnit',report)
    return report
