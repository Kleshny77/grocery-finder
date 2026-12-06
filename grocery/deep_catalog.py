"""Conservative evidence for a declared online catalogue, separate from the shelf."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from itertools import combinations
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
import uuid

from .catalog_fields import catalog_field_coverage
from .models import Offer, SearchRequest, now
from .discounts import price_is_current
from .market import canonical_text
from .normalize import amount_from_name, assorted_product, clean, distance, nutrition_energy_conflicts
from .offer_state import PRICE_MAX_AGE_SECONDS, STOCK_MAX_AGE_SECONDS, evidence_age
from .product_media import verified_photo
from .ranking import normalized_address, relevance


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def branch_matches(first, second):
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    if (not first.get('id') or str(first['id']) != str(second.get('id')) or not normalized_address(first.get('address')) or
        normalized_address(first.get('address')) != normalized_address(second.get('address'))):
        return False
    coords = [point.get(key) for point in (first, second) for key in ('latitude', 'longitude')]
    return all(type(value) in {int,float} and isfinite(value) for value in coords) and distance(*coords) <= 25


CATEGORY_SCOPE = 'published_product_category'


def ordered_listing_variants(rows):
    return [(row['sku'], clean(name).casefold() if isinstance(name := row.get('name'),str) else '')
            for row in rows]


def listing_variant_fingerprint(variants):
    if any(not name for _, name in variants):
        return None
    return hashlib.sha256(encoded(variants).encode()).hexdigest()


def checked_category(category):
    if (not isinstance(category,dict) or type(category.get('id')) is not int or category['id']<=0
            or not isinstance(category.get('title'),str) or not category['title'].strip()):
        raise ValueError('snapshot_category_context_invalid')
    path = category.get('path')
    if (not isinstance(path,list) or not path or not all(isinstance(node,dict)
            and type(node.get('id')) is int and node['id']>0
            and isinstance(node.get('title'),str) and node['title'].strip() for node in path)
            or len({node['id'] for node in path})!=len(path)
            or path[-1]['id']!=category['id'] or path[-1]['title']!=category['title']):
        raise ValueError('snapshot_category_context_invalid')
    selected = {'id':category['id'],'title':category['title'],
                'path':[{'id':node['id'],'title':node['title']} for node in path]}
    if 'child_ids' in category:
        children = category['child_ids']
        path_ids = {node['id'] for node in path}
        if (not isinstance(children,list) or any(type(child) is not int or child<=0 or child in path_ids
                                                 for child in children)
                or len(set(children))!=len(children)):
            raise ValueError('snapshot_category_context_invalid')
        selected['child_ids'] = sorted(children)
    return selected


def published_evidence(*, scope, revision, full_positions, consistency, source_limited, shelf_reference=False):
    online_complete = bool(scope == 'published_catalog' and revision and full_positions and consistency and not source_limited)
    return {
        'level': 'published_catalog_complete' if online_complete else scope,
        'published_catalog_complete': online_complete,
        'shelf_assortment_complete': False,
        'shelf_reference': 'independent_reference_needs_reconciliation' if shelf_reference else 'independent_reference_missing',
    }


def snapshot_listing_manifest(context, pages):
    """Describe the saved listing windows without reading any product fields."""
    totals = {page['total'] for page in pages}
    total = next(iter(totals)) if len(totals) == 1 else None
    size = context['page_size']
    indexed = {page['offset']:page for page in pages}
    rows = [row for page in pages for row in page['rows']]
    ids = {row['sku'] for row in rows}
    duplicates = len(rows)-len(ids)
    gaps = []
    reached_tail = bool(pages and pages[-1]['next_offset'] is None)
    if total is not None:
        for offset in range(0,total,size):
            page = indexed.get(offset)
            received = len(page['rows']) if page else 0
            expected = min(size,total-offset)
            if received < expected:
                gap = {'offset':offset,'expected':expected,'received':received,
                       'reason':'source_short_page' if page else 'not_requested'}
                if page and page.get('empty_prefix_probe'):
                    gap['empty_prefix_probe'] = page['empty_prefix_probe']
                gaps.append(gap)
    full_positions = bool(total is not None and total==len(ids) and not gaps and reached_tail)
    consistency = len(totals)==1 and not duplicates
    limited = any(page['source_limited'] for page in pages)
    evidence = published_evidence(scope=context['scope'],revision=context['source_revision'],
        full_positions=full_positions,consistency=consistency,source_limited=limited)
    if category := context.get('category'):
        echo = {'id':category['id'],'title':category['title']}
        reader_verified = bool(pages) and all(page.get('category_echo')==echo for page in pages)
        replay = (pages[-1].get('category_head_replay') or {}) if reached_tail else {}
        excluded = {row['sku'] for row in rows if row.get('price_state') == 'excluded_adult'}
        evidence['category_listing'] = {**category,'reported_total':total,'observed_unique_skus':len(ids),
            'excluded_adult_skus':len(excluded),
            'category_echo_verified_for_all_windows':reader_verified,'head_rechecked':bool(replay),
            'head_rechecked_at':replay.get('observed_at'),'head_variants_rechecked':'ordered_variants_sha256' in replay,
            'declared_count_matched':bool(reader_verified and replay and full_positions and consistency and not limited)}
    return ({
        'reported_total':total,'reported_totals':sorted(totals),'pages':len(pages),'unique_skus':len(ids),
        'duplicate_rows':duplicates,'gaps':gaps,'source_limited':limited,'reached_tail':reached_tail,
        'next_unread_offset':next((gap['offset'] for gap in gaps if gap['reason']=='not_requested'),None),
        **evidence,
    }, rows, ids)


def field_freshness(stamp, maximum_age, clock, *, valid_until=None, cached=False):
    age = evidence_age(stamp, as_of=clock)
    if age is None or age < 0:
        state = 'unknown'
    elif not price_is_current(valid_until, clock):
        state = 'expired'
    elif cached or age > maximum_age:
        state = 'stale'
    else:
        state = 'fresh'
    return {'state': state, 'observed_at': stamp, 'age_seconds': int(age) if age is not None and age >= 0 else None}


def price_matches_snapshot(row, context):
    offer = row.get('offer') or {}
    if not isinstance(offer, dict):
        return False
    price = offer.get('price_rub')
    return (row.get('price_state') == 'priced' and type(price) in {int, float} and isfinite(price) and price > 0
            and not offer.get('price_is_reference_only') and offer.get('price_audience') != 'personal'
            and offer.get('source') == context['source'] and offer.get('sales_channel') == context['channel']
            and row.get('sku') == (offer.get('catalog_product_id') or offer.get('id'))
            and offer.get('store_context_verified') is True
            and branch_matches(context['store'], offer.get('store') or {}))


def snapshot_conditional_price(row, context, detail, clock, maximum_age):
    quote = detail.get('conditional_price_observation')
    stamp = detail.get('conditional_price_checked_at')
    name = detail.get('verified_name')
    if (context['source'] != 'magnit' or context['channel'] != 'magnit_in_store'
            or row.get('price_state') != 'quantity_required' or not isinstance(quote, dict)
            or detail.get('last_attempt_state') != 'verified'
            or not stamp or stamp != detail.get('name_observed_at')
            or not detail_field_matches_variant(detail, stamp)
            or not isinstance(name, str) or not row.get('name')
            or canonical_text(name) != canonical_text(row['name'])):
        return None
    valid_until = quote.get('valid_until')
    loyalty = quote.get('requires_loyalty', False)
    if (evidence_age(valid_until, as_of=clock) is None
            or type(quote.get('minimum_quantity')) is not int or quote['minimum_quantity'] < 2
            or (loyalty is not True and loyalty is not None)
            or not isinstance(quote.get('condition'), str) or not quote['condition']
            or any(type(value) not in (int, float) or not isfinite(value) or value <= 0
                   for value in (quote.get('advertised_price_rub'), quote.get('minimum_total_rub')))):
        return None
    freshness = field_freshness(stamp, maximum_age, clock, valid_until=valid_until)
    if freshness['state'] == 'unknown':
        return None
    return {**quote, 'source': 'magnit_exact_pdp', 'freshness': freshness}


def row_freshness(page, row, context, clock, price_max_age_seconds, stock_max_age_seconds, *, detail=None):
    offer = row.get('offer') or {}
    price_stamp = (offer.get('observed_at') or page['observed_at']) if price_matches_snapshot(row, context) else None
    stock_state = row.get('availability', 'unknown')
    stock_stamp = (row.get('stock_observed_at') or offer.get('stock_observed_at') or page['observed_at']
                   if stock_state in {'available', 'unavailable'} else None)
    price = field_freshness(price_stamp, price_max_age_seconds, clock,
                            valid_until=offer.get('price_valid_until'), cached=offer.get('cache_hit', False))
    stock = field_freshness(stock_stamp, stock_max_age_seconds, clock, cached=offer.get('cache_hit', False))
    stock_evidence = row.get('stock_evidence') or offer.get('stock_evidence')
    detail = detail or {}
    observation = detail.get('stock_observation')
    name = detail.get('verified_name')
    if (context['source']=='magnit' and context['channel']=='magnit_in_store' and isinstance(observation,dict)
            and observation.get('evidence')=='magnit_exact_pdp'
            and observation.get('availability') in {'available','unavailable'}
            and isinstance(name,str) and row.get('name') and canonical_text(name)==canonical_text(row['name'])):
        stamp = observation.get('observed_at')
        age = evidence_age(stamp,as_of=clock)
        listing_age = evidence_age(stock_stamp,as_of=clock)
        if (age is not None and age>=0 and (listing_age is None or listing_age<0 or age<listing_age)
                and detail_field_matches_variant(detail,stamp)):
            stock = field_freshness(stamp,stock_max_age_seconds,clock)
            stock_state = observation['availability']
            stock_evidence = observation['evidence']
    if stock_evidence:
        stock['evidence'] = stock_evidence
    stock['reported_state'] = stock_state
    stock['availability'] = stock_state if stock['state'] == 'fresh' else 'unknown'
    return {'price': price, 'stock': stock}


def freshness_policy(clock, price, stock):
    return {'as_of': clock.isoformat(), 'price_max_age_seconds': price, 'stock_max_age_seconds': stock}


def branch_card_freshness(skus, prices, cards, clock, *, stock_statuses=None):
    states = ('fresh', 'stale', 'expired', 'unknown')
    counts = {field: dict.fromkeys(states, 0) for field in ('price', 'stock')}
    if stock_statuses is None:
        stock_statuses = {'in_stock':'available', 'out_of_stock':'unavailable', 'limited':'limited'}
    available = dict.fromkeys((*stock_statuses.values(), 'unknown'), 0)
    for sku in skus:
        price = prices.get(sku, {})
        amount = price.get('price_rub')
        expires = price.get('price_valid_until')
        price_stamp = None
        if (type(amount) in (float, int) and isfinite(amount) and amount > 0
                and (expires is None or evidence_age(expires, as_of=clock) is not None)):
            price_stamp = price.get('observed_at')
        quote = field_freshness(price_stamp, PRICE_MAX_AGE_SECONDS, clock,
                                valid_until=expires, cached=price.get('cache_hit', False))
        counts['price'][quote['state']] += 1

        card = cards.get(sku, {})
        listing_status = stock_statuses.get(card.get('published_availability'))
        stock = field_freshness(card.get('observed_at') if listing_status else None,
                                STOCK_MAX_AGE_SECONDS, clock, cached=card.get('cache_hit', False))
        counts['stock'][stock['state']] += 1
        available[listing_status if stock['state'] == 'fresh' else 'unknown'] += 1
    return freshness_policy(clock, PRICE_MAX_AGE_SECONDS, STOCK_MAX_AGE_SECONDS) | counts | {
        'catalog_availability': available,
    }


NUTRITION_FIELDS = ('kcal','protein','fat','carbs')
NATIVE_NUTRITION_CHECK_STATES = ('not_published', 'unreadable', 'partial', 'complete', 'conflicting')


def exact_nutrition_values(nutrition):
    """Keep only explicitly read scalar values with a confirmed measurement basis."""
    if not isinstance(nutrition,dict) or nutrition.get('basis') not in ('100g','100ml'):
        return None
    values = {field:value for field in NUTRITION_FIELDS if (value := nutrition.get(field)) is not None}
    if not values or any(type(value) not in (int,float) or not isfinite(value) or value<0 for value in values.values()):
        return None
    ranges = nutrition.get('ranges', {})
    if not isinstance(ranges,dict) or not all(
        field in values and isinstance(bounds,list) and len(bounds)==2
        and all(type(bound) in (int,float) and bound==values[field] for bound in bounds)
        for field, bounds in ranges.items() if field in NUTRITION_FIELDS):
        return None
    return {'basis':nutrition['basis'],**values}


def kbju_complete(nutrition):
    """Require all four scalar values even when the parser preserves a range."""
    values = exact_nutrition_values(nutrition)
    return values is not None and len(values)==len(NUTRITION_FIELDS)+1


def overlapping_nutrition_differences(first, second):
    return [field for field in NUTRITION_FIELDS
            if first.get(field) is not None and second.get(field) is not None and first[field]!=second[field]]


def snapshot_photo_working(source, photo):
    return verified_photo(source,photo) is not None


def exact_detail_name(row, detail):
    name = detail.get('verified_name')
    return (isinstance(name,str) and bool(name) and bool(row.get('name'))
            and detail_field_matches_variant(detail,detail.get('name_observed_at'))
            and canonical_text(name)==canonical_text(row['name']))


def native_exact_photo(source, row, detail):
    if unresolved_assortment_variant(source,row,detail) or not exact_detail_name(row,detail):
        return None
    photo = verified_photo(source,detail.get('photo_observation'))
    if photo and detail_field_matches_variant(detail,photo['checked_at']):
        return photo
    return None


def snapshot_photo_fields(source, rows, details, reused, variant_conflicts=None, *, witnesses=None):
    """Keep fetch results intact while withholding photos with contradictory evidence."""
    from .magnit_listing_fields import image_asset

    choices = {sku:(fields['photo'],'reused') for sku,fields in reused.items() if 'photo' in fields}
    for sku, detail in details.items():
        if sku in rows and (photo := native_exact_photo(source,rows[sku],detail)):
            choices[sku] = photo,'native'
    if source != 'magnit':
        return {sku:{'state':'confirmed','source':origin} for sku,(_,origin) in choices.items()}

    def keys(photo):
        url = photo['url']
        fields = [('url',url),('sha256',photo['sha256'])]
        if asset := image_asset(url):
            fields.append(('asset',asset))
        return fields

    owners = defaultdict(set)
    chosen_keys = {sku:keys(photo) for sku,(photo,_) in choices.items()}
    for sku, photo_keys in chosen_keys.items():
        for key in photo_keys:
            owners[key].add(sku)
    for sku, detail in details.items():
        if sku not in rows or not detail.get('photo_gallery_observations'):
            continue
        for photo in label_photos(source,rows[sku],detail):
            for key in keys(photo):
                owners[key].add(sku)

    if witnesses is not None:
        for key, skus in owners.items():
            for sku in skus:
                witnesses.setdefault(sku, {'observed': set()})['observed'].add(key)

    projected = {}
    for sku, (photo, origin) in choices.items():
        matches = sorted(key[0] for key in chosen_keys[sku] if len(owners[key]) > 1)
        reviews = (variant_conflicts or {}).get(sku,{}).get(photo['sha256'])
        if reviews:
            projected[sku] = {'state':'variant_conflict','reviews':reviews}
        elif matches:
            projected[sku] = {'state':'cross_sku_shared_photo','matched_by':matches}
        else:
            projected[sku] = {'state':'confirmed','source':origin}
            if witnesses is not None:
                witnesses[sku]['verified'] = chosen_keys[sku]
            continue
        if sku in reused:
            # The inherited fields are a projection, never the saved source observations.
            reused[sku].pop('photo',None)
            if not reused[sku]:
                reused.pop(sku)
    return projected


def latest_listing_rows(pages):
    return {row['sku']:(page,row) for page in sorted(pages,key=lambda page:page['observed_at'])
            for row in page['rows']}


def unresolved_detail_conflicts(detail):
    return {field for field, event in (detail.get('last_conflicts') or {}).items()
            if not event.get('matched_again_at')}


DETAIL_IDENTITY_REJECTIONS = {'variant_unverified','excluded_adult'}


def detail_field_matches_variant(detail, field_observed_at):
    if detail.get('state') != 'verified' or detail.get('last_attempt_state') in DETAIL_IDENTITY_REJECTIONS:
        return False
    identity = (detail.get('last_conflicts') or {}).get('identity')
    if not identity:
        return True
    matched_at = identity.get('matched_again_at')
    return bool(matched_at and isinstance(field_observed_at,str) and field_observed_at >= matched_at)


def native_nutrition_check(row, detail):
    check = detail.get('native_nutrition_check') or {}
    title = detail.get('verified_name')
    if (check.get('state') in NATIVE_NUTRITION_CHECK_STATES and isinstance(check.get('observed_at'), str)
            and isinstance(title, str) and row.get('name') and row.get('price_state') != 'excluded_adult'
            and canonical_text(title) == canonical_text(row['name'])
            and detail_field_matches_variant(detail, check['observed_at'])):
        return check
    return {'state': 'unknown'}


def unresolved_assortment_variant(source, row, detail):
    return source == 'magnit' and (manufacturer_unspecified(row, detail) or assorted_product(row.get('name'))
                                   or assorted_product(detail.get('verified_name')))


def manufacturer_unspecified(row, detail):
    return row.get('manufacturer_varies') is True or bool(detail.get('manufacturer_variation_observed_at'))


def label_photos(source, row, detail):
    gallery = detail.get('photo_gallery') or {}
    title = detail.get('verified_name')
    if not (row.get('price_state')!='excluded_adult'
            and not unresolved_assortment_variant(source,row,detail)
            and detail.get('last_attempt_state')=='verified' and row.get('name')
            and isinstance(title,str) and canonical_text(title)==canonical_text(row['name'])
            and gallery.get('observed_at')==detail.get('name_observed_at')
            and detail_field_matches_variant(detail, gallery.get('observed_at'))):
        return []
    primary = detail.get('photo_observation') or {}
    observations = detail.get('photo_gallery_observations') or {}
    photos = []
    for url in gallery.get('urls', ()):
        recorded = observations.get(url) or {}
        if primary.get('url')==url and primary.get('checked_at','') > recorded.get('checked_at',''):
            recorded = primary
        photo = verified_photo(source, recorded)
        if photo and detail_field_matches_variant(detail, photo['checked_at']):
            photos.append(photo)
    return photos


def listing_gtin(row):
    offer = row.get('offer') or {}
    gtin = offer.get('gtin')
    return gtin.zfill(14) if offer.get('gtin_verified') and isinstance(gtin,str) and gtin.strip('0') else None


def pictured_package_evidence(source, row, detail, labels):
    if not labels:
        return {}
    attached = [label for photo in label_photos(source,row,detail)
                if (label := labels.get(photo['sha256'])) and label['photo']['url']==photo['url']
                and label['name']==row['name']]
    if not attached:
        return {}
    identities = [{field:entry[field] for field in ('gtin','name','package_amount','package_unit','photo','recorded_at')}
                  for entry in attached]
    gtins = {identity['gtin'].zfill(14) for identity in identities}
    readable = [entry for entry in attached if entry.get('nutrition')]
    published_gtin = listing_gtin(row)
    if len(gtins)>1 or published_gtin and published_gtin not in gtins:
        result = {'conflicting_package_identities':identities}
        if readable:
            result['conflicting_package_labels'] = readable
        return result
    result = {'pictured_package_identity':identities[0]}
    if not readable:
        return result
    if any(first['basis']!=second['basis'] or overlapping_nutrition_differences(first,second)
           for first,second in combinations((entry['nutrition'] for entry in readable),2)):
        return result | {'conflicting_package_labels':readable}
    branch_nutrition = detail.get('nutrition') or (row.get('offer') or {}).get('nutrition') or {}
    if complete := next((entry for entry in readable if kbju_complete(entry['nutrition'])),None):
        return result | {'pictured_package_nutrition':compare_package_label(complete,detail,branch_nutrition)}
    return result | {'pictured_package_partial_labels':[compare_package_label(entry,detail,branch_nutrition)
                                                       for entry in readable]}


def compare_package_label(label, detail, branch_nutrition):
    values = label['nutrition']
    published = [field for field in NUTRITION_FIELDS if branch_nutrition.get(field) is not None]
    changed = []
    if (unresolved_detail_conflicts(detail) & {'nutrition','nutrition_blocks'}
            or detail.get('nutrition') and not detail_field_matches_variant(detail,detail.get('nutrition_observed_at'))):
        relation = 'unverified'
    elif not published:
        relation = 'not_published'
    elif branch_nutrition.get('basis') != values['basis']:
        relation = 'different_basis'
    else:
        changed = overlapping_nutrition_differences(values,branch_nutrition)
        if changed:
            relation = 'conflict'
        elif not any(field in values for field in published):
            relation = 'no_shared_fields'
        else:
            fully_matches = kbju_complete(values) and len(published)==len(NUTRITION_FIELDS)
            relation = 'agrees' if fully_matches else 'agrees_on_published_fields'
    return label | {'branch_comparison':{'state':relation,'different_fields':changed}}


def snapshot_nutrition_evidence(row, page, detail, package, inherited):
    """Resolve one exact variant without crediting contradictory evidence."""
    from .catalog_category_fields import nutrition_agrees

    if row.get('price_state') == 'excluded_adult' or not row.get('name') or manufacturer_unspecified(row, detail):
        return {'state':'unknown'}
    conflicts = unresolved_detail_conflicts(detail)
    if (conflicts & {'identity','nutrition','nutrition_blocks'}
            or 'conflicting_package_identities' in package or 'conflicting_package_labels' in package):
        return {'state':'conflicting'}
    if detail.get('last_attempt_state') in DETAIL_IDENTITY_REJECTIONS:
        return {'state':'unknown'}

    detail_at = detail.get('nutrition_observed_at')
    direct = (detail.get('nutrition')
              if detail_at and canonical_text(detail.get('verified_name',''))==canonical_text(row['name'])
              and detail_field_matches_variant(detail,detail_at) else None)
    offer = row.get('offer') or {}
    listed = offer.get('nutrition')
    if (offer.get('source') == 'magnit' and any(nutrition_energy_conflicts(label)
                                               for label in (direct, listed) if isinstance(label,dict))):
        return {'state':'conflicting'}
    catalog = None
    if kbju_complete(direct):
        catalog = {'source':'catalog_detail','values':direct,'observed_at':detail_at}
    elif kbju_complete(listed):
        catalog = {'source':'catalog_listing','values':listed,'observed_at':page['observed_at']}
    elif (parent_nutrition := inherited.get('nutrition')) and kbju_complete(parent_nutrition.get('value')):
        catalog = {'source':parent_nutrition.get('source', 'catalog_parent'),'values':parent_nutrition['value'],
                   'observed_at':parent_nutrition.get('observed_at')}
    if catalog and not all(nutrition_agrees(catalog['values'],other) for other in (direct,listed)):
        return {'state':'conflicting'}
    if catalog:
        catalog['values'] = {field:catalog['values'][field] for field in ('basis',*NUTRITION_FIELDS)}

    for partial in package.get('pictured_package_partial_labels',()):
        if partial['branch_comparison']['state'] not in {'agrees_on_published_fields','not_published','no_shared_fields'}:
            return {'state':'conflicting'}
        if catalog and not nutrition_agrees(catalog['values'],partial['nutrition']):
            return {'state':'conflicting'}
    if label := package.get('pictured_package_nutrition'):
        if label['branch_comparison']['state'] not in {'agrees','agrees_on_published_fields','not_published'}:
            return {'state':'conflicting'}
        values = label['nutrition']
        pictured = {'source':'package_photo','values':values,
                    'observed_at':label.get('nutrition_recorded_at',label['recorded_at'])}
        if not catalog:
            return {'state':'package_only',**pictured}
        if not nutrition_agrees(catalog['values'],values):
            return {'state':'conflicting'}
        return {'state':'agree','source':'catalog_and_package','values':values,'catalog':catalog,'package':pictured}
    if catalog:
        return {'state':'catalog_only',**catalog}
    if conflict := inherited.get('nutrition_conflict') or inherited.get('identity_conflict'):
        return {'state':'conflicting','source':conflict.get('source','catalog_parent')}
    return {'state':'unknown'}


def detail_excluded_adult(detail):
    identity = (detail.get('last_conflicts') or {}).get('identity', {})
    return (detail.get('last_attempt_state',detail['state']) == 'excluded_adult'
            or identity.get('state') == 'excluded_adult' and not identity.get('matched_again_at'))


def detail_needs_card_retry(detail):
    return (not detail.get('verified_name') or not detail.get('category_ids')
            or not kbju_complete(detail.get('nutrition')) or unresolved_detail_conflicts(detail)
            or not detail_field_matches_variant(detail,detail.get('category_observed_at'))
            or not detail_field_matches_variant(detail,detail.get('nutrition_observed_at')))


def update_detail_photo(detail, photo):
    earlier = detail.get('photo_observation')
    if (isinstance(photo,dict) and photo.get('state')=='unverified'
            and isinstance(earlier,dict) and earlier.get('state')=='working'):
        detail['photo_last_attempt'] = photo
    else:
        detail['photo_observation'] = photo
        detail.pop('photo_last_attempt',None)


def pending_gallery_urls(detail):
    photo = detail.get('photo_observation')
    gallery = detail.get('photo_gallery')
    if not isinstance(photo, dict) or not isinstance(gallery, dict):
        return []
    urls = gallery.get('urls')
    pending = photo.get('remaining_gallery_urls')
    if (photo.get('state') != 'unverified' or photo.get('resume_reason') != 'local_budget'
            or not isinstance(urls, list) or not isinstance(pending, list) or not pending
            or urls[:2][-len(pending):] != pending
            or not detail_field_matches_variant(detail,gallery.get('observed_at'))):
        return []
    return pending


class CatalogSnapshots:
    def __init__(self, path, *, read_only=False):
        self.path = path
        self.read_only = read_only
        if read_only:
            return
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS deep_snapshots(id TEXT PRIMARY KEY, context TEXT NOT NULL, started_at TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS deep_snapshot_decisions(
                snapshot_id TEXT PRIMARY KEY, data TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS deep_pages(snapshot_id TEXT NOT NULL, offset INTEGER NOT NULL,
                recorded_at TEXT NOT NULL, content_hash TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(snapshot_id,offset))''')
            db.execute('''CREATE TABLE IF NOT EXISTS deep_snapshot_details(snapshot_id TEXT NOT NULL, sku TEXT NOT NULL,
                observed_at TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(snapshot_id,sku))''')
            db.execute('''CREATE TABLE IF NOT EXISTS deep_package_labels(snapshot_id TEXT NOT NULL, sku TEXT NOT NULL,
                photo_sha256 TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(snapshot_id,sku,photo_sha256))''')
            db.execute('''CREATE TABLE IF NOT EXISTS deep_photo_variant_conflicts(
                sku TEXT NOT NULL, variant TEXT NOT NULL, photo_sha256 TEXT NOT NULL,
                attribute TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(sku,variant,photo_sha256,attribute))''')

    def connect(self):
        if self.read_only:
            return sqlite3.connect(Path(self.path).resolve().as_uri() + '?mode=ro', uri=True)
        return sqlite3.connect(self.path)

    def start(self, source, store, channel, sort, page_size, *, zone=None, revision=None,
              scope='published_catalog', schema=1, category=None, menu_sha256=None, menu_observed_at=None,
              menu_first_observed_at=None):
        context = {'source':source, 'store':store, 'channel':channel, 'sort':sort, 'page_size':page_size,
                   'zone':zone, 'source_revision':revision, 'scope':scope, 'schema':schema}
        if scope==CATEGORY_SCOPE:
            context['category'] = checked_category(category)
        elif category is not None:
            raise ValueError('snapshot_category_context_invalid')
        if menu_sha256 is not None:
            if (source != 'magnit' or channel != 'magnit_in_store' or scope != CATEGORY_SCOPE
                    or not isinstance(menu_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', menu_sha256)):
                raise ValueError('snapshot_category_menu_invalid')
            context['menu_sha256'] = menu_sha256
        if menu_observed_at is not None or menu_first_observed_at is not None:
            from .coverage_signals import stamp

            observed = stamp(menu_observed_at)
            first = stamp(menu_first_observed_at)
            if (menu_sha256 is None or observed is None
                    or menu_first_observed_at is not None and (first is None or first > observed)):
                raise ValueError('snapshot_category_menu_invalid')
            context['menu_observed_at'] = menu_observed_at
            if menu_first_observed_at is not None:
                context['menu_first_observed_at'] = menu_first_observed_at
        ident = uuid.uuid4().hex
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO deep_snapshots VALUES(?,?,?)', (ident,encoded(context),now()))
        return ident

    def context(self, ident):
        with closing(self.connect()) as db:
            row = db.execute('SELECT context,started_at FROM deep_snapshots WHERE id=?',(ident,)).fetchone()
        if row is None:
            raise ValueError('snapshot_unknown')
        return dict(json.loads(row[0]), started_at=row[1])

    def page(self, ident, offset):
        with closing(self.connect()) as db:
            row = db.execute('SELECT data FROM deep_pages WHERE snapshot_id=? AND offset=?',(ident,offset)).fetchone()
        return json.loads(row[0]) if row else None

    def record(self, ident, *, store, channel, offset, total, next_offset, rows, observed_at,
               source_revision=None, source_limited=False, category_counts=None, empty_prefix_probe=None,
               resume_boundary=None, prefix_transition=None, category_echo=None, category_head_replay=None):
        expected = self.context(ident)
        if not branch_matches(expected['store'],store) or expected['channel'] != channel:
            raise ValueError('snapshot_context_changed')
        category = expected.get('category')
        if category and (not isinstance(category_echo,dict) or type(category_echo.get('id')) is not int
                         or category_echo.get('id')!=category['id'] or category_echo.get('title')!=category['title']):
            raise ValueError('category_context_mismatch')
        if category_echo is not None and not category:
            raise ValueError('category_context_mismatch')
        size = expected['page_size']
        empty_category = category and total==0 and offset==0 and next_offset is None and not rows
        if (type(total) is not int or type(offset) is not int or offset < 0 or offset % size
                or (total<=offset and not empty_category) or len(rows) > min(total-offset,size)):
            raise ValueError('snapshot_invalid_window')
        if next_offset is None and offset + size < total:
            raise ValueError('incomplete_tail')
        if next_offset is not None and (next_offset != offset+size or next_offset >= total):
            raise ValueError('snapshot_nonadjacent_cursor')
        if source_revision != expected['source_revision']:
            raise ValueError('snapshot_revision_changed')
        keys = [row['sku'] for row in rows]
        if any(not isinstance(sku,str) or not sku for sku in keys) or len(set(keys)) != len(keys):
            raise ValueError('snapshot_repeated_sku')
        payload = {'offset':offset,'total':total,'next_offset':next_offset,'rows':rows,
                   'source_revision':source_revision,'source_limited':source_limited,'category_counts':category_counts}
        if category:
            payload['category_echo'] = {'id':category_echo['id'],'title':category_echo['title']}
        # Page replays compare content, independent of the new read's clock.
        hash_rows = []
        for row in rows:
            normalized = {k:v for k,v in row.items() if k != 'stock_observed_at'}
            if normalized.get('offer') and 'stock_observed_at' in normalized['offer']:
                normalized['offer'] = {k:v for k,v in normalized['offer'].items() if k != 'stock_observed_at'}
            hash_rows.append(normalized)
        fingerprint = hashlib.sha256(encoded(dict(payload, rows=hash_rows)).encode()).hexdigest()
        if empty_prefix_probe is not None:
            payload['empty_prefix_probe'] = empty_prefix_probe
        if resume_boundary is not None:
            if 'ordered_variants_sha256' in resume_boundary:
                previous_page = self.page(ident,offset-size)
                if (not previous_page or previous_page['next_offset']!=offset
                        or resume_boundary.get('offset')!=offset-size or resume_boundary.get('next_offset')!=offset
                        or not (variants := listing_variant_fingerprint(ordered_listing_variants(previous_page['rows'])))
                        or resume_boundary['ordered_variants_sha256']!=variants):
                    raise ValueError('snapshot_boundary_changed')
            payload['resume_boundary'] = resume_boundary
        if prefix_transition is not None:
            payload['prefix_transition'] = prefix_transition
        if category_head_replay is not None:
            head = (self.page(ident,0) or {}).get('rows') if offset else rows
            if (not category or next_offset is not None or not isinstance(category_head_replay,dict)
                    or type(category_head_replay.get('category_id')) is not int
                    or category_head_replay['category_id']!=category['id']
                    or type(category_head_replay.get('total')) is not int or category_head_replay['total']!=total
                    or evidence_age(category_head_replay.get('observed_at')) is None
                    or not isinstance(head,list)
                    or category_head_replay.get('ordered_sku_ids')!=[row['sku'] for row in head]):
                raise ValueError('snapshot_category_head_mismatch')
            if 'ordered_variants_sha256' in category_head_replay:
                variants = listing_variant_fingerprint(ordered_listing_variants(head))
                if variants is None or category_head_replay['ordered_variants_sha256']!=variants:
                    raise ValueError('snapshot_category_head_mismatch')
            payload['category_head_replay'] = category_head_replay
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT content_hash FROM deep_pages WHERE snapshot_id=? AND offset=?',(ident,offset)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise ValueError('snapshot_changed_window')
                return False
            if db.execute('SELECT 1 FROM deep_snapshot_decisions WHERE snapshot_id=?', (ident,)).fetchone():
                raise ValueError('snapshot_sealed')
            db.execute('INSERT INTO deep_pages VALUES(?,?,?,?,?)',(ident,offset,observed_at,fingerprint,encoded(payload)))
        return True

    def pages(self, ident):
        with closing(self.connect()) as db:
            entries = db.execute('SELECT data,recorded_at FROM deep_pages WHERE snapshot_id=? ORDER BY offset',(ident,)).fetchall()
        return [dict(json.loads(raw), observed_at=stamp) for raw,stamp in entries]

    def details(self, ident, sku=None):
        with closing(self.connect()) as db:
            if self.read_only and not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_snapshot_details'").fetchone():
                return {}
            details = db.execute("""SELECT sku,observed_at,data FROM deep_snapshot_details
                WHERE snapshot_id=? AND (? IS NULL OR sku=?)""",(ident,sku,sku)).fetchall()
        return {key: dict(json.loads(raw), observed_at=stamp) for key, stamp, raw in details}

    def latest_listing(self, ident, sku, *, pages=None):
        pages = self.pages(ident) if pages is None else pages
        # Match the manifest's stable sort when two observations share a clock.
        return max(((page,row) for page in reversed(pages) for row in reversed(page['rows']) if row['sku']==sku),
                   key=lambda pair: pair[0]['observed_at'], default=None)

    def photo_variant_conflicts(self, rows):
        if not rows:
            return {}
        variants = dict(ordered_listing_variants(rows.values()))
        found = defaultdict(lambda:defaultdict(list))
        with closing(self.connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_photo_variant_conflicts'").fetchone():
                return {}
            for sku, name, digest, data in db.execute('''SELECT sku,variant,photo_sha256,data
                    FROM deep_photo_variant_conflicts WHERE sku IN (SELECT value FROM json_each(?))
                    ORDER BY sku,variant,photo_sha256,attribute''',(encoded(list(variants)),)):
                if variants[sku]==name:
                    found[sku][digest].append(json.loads(data))
        return found

    def record_photo_variant_conflict(self, ident, sku, photo_sha256, *, attribute, catalog_value, photo_value):
        if (not isinstance(attribute,str) or not re.fullmatch(r'[a-z][a-z_]{1,39}',attribute)
                or not all(isinstance(value,str) and 0<len(clean(value))<=120 for value in (catalog_value,photo_value))
                or clean(catalog_value).casefold()==clean(photo_value).casefold()):
            raise ValueError('photo_variant_conflict_invalid')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            context = self.context(ident)
            listing = self.latest_listing(ident,sku)
            if context['source']!='magnit' or not listing:
                raise ValueError('photo_variant_conflict_context_unverified')
            _, row = listing
            found = db.execute('SELECT data FROM deep_snapshot_details WHERE snapshot_id=? AND sku=?',
                               (ident,sku)).fetchone()
            detail = json.loads(found[0]) if found else {}
            photo = next((p for p in label_photos('magnit',row,detail) if p['sha256']==photo_sha256),None)
            if photo is None:
                raise ValueError('photo_variant_conflict_image_unverified')
            variant = clean(row['name']).casefold()
            key = (sku,variant,photo_sha256,attribute)
            claim = {'attribute':attribute,'catalog_value':clean(catalog_value),'photo_value':clean(photo_value)}
            previous = db.execute('''SELECT data FROM deep_photo_variant_conflicts
                                  WHERE sku=? AND variant=? AND photo_sha256=? AND attribute=?''',key).fetchone()
            if previous:
                recorded = json.loads(previous[0])
                if any(recorded[field]!=value for field,value in claim.items()):
                    raise ValueError('photo_variant_conflict_disagrees_with_review')
                return False
            record = claim | {'snapshot_id':ident,'photo':photo,'recorded_at':now()}
            db.execute('INSERT INTO deep_photo_variant_conflicts VALUES (?,?,?,?,?)', (*key,encoded(record)))
        return True

    def package_labels(self, ident, sku=None, *, variant_conflicts=None):
        with closing(self.connect()) as db:
            if self.read_only and not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_package_labels'").fetchone():
                return {}
            entries = db.execute("""SELECT sku,photo_sha256,data FROM deep_package_labels
                WHERE snapshot_id=?1 AND (?2 IS NULL OR sku=?2)""",(ident,sku)).fetchall()
        result = defaultdict(dict)
        if not entries:
            return result
        if variant_conflicts is None and self.context(ident)['source']=='magnit':
            rows = {key:row for key,(_,row) in latest_listing_rows(self.pages(ident)).items()
                    if sku is None or sku==key}
            variant_conflicts = self.photo_variant_conflicts(rows)
        for key, digest, raw in entries:
            if digest not in (variant_conflicts or {}).get(key,{}):
                label = json.loads(raw)
                if label['gtin'].strip('0'):
                    result[key][digest] = label
        return result

    def record_package_label(self, ident, sku, photo_sha256, *, name, package_amount, package_unit, gtin, nutrition=None):
        if not (isinstance(gtin,str) and gtin.strip('0') and re.fullmatch(r'(?:[0-9]{8}|[0-9]{12,14})',gtin)
                and sum(int(digit)*(1 if i%2==0 else 3) for i,digit in enumerate(reversed(gtin))) % 10 == 0):
            raise ValueError('package_label_gtin_invalid')
        values = exact_nutrition_values(nutrition)
        if nutrition is not None and values is None:
            raise ValueError('package_label_nutrition_invalid')
        context = self.context(ident)
        listing = self.latest_listing(ident,sku)
        if not listing:
            raise ValueError('package_label_sku_not_in_snapshot')
        _, row = listing
        if (not isinstance(name,str) or not row.get('name') or canonical_text(name)!=canonical_text(row['name'])
                or type(package_amount) not in {int,float} or package_unit not in ('g','ml','piece')
                or (package_amount,package_unit) != amount_from_name(row['name'])):
            raise ValueError('package_label_variant_mismatch')
        if (published_gtin := listing_gtin(row)) and published_gtin!=gtin.zfill(14):
            raise ValueError('package_label_gtin_mismatch')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT data FROM deep_snapshot_details WHERE snapshot_id=? AND sku=?',(ident,sku)).fetchone()
            detail = json.loads(found[0]) if found else {}
            photos = label_photos(context['source'],row,detail)
            photo = next((photo for photo in photos if photo['sha256']==photo_sha256),None)
            if not photo:
                raise ValueError('package_label_photo_unverified')
            label = {'evidence':'visually_read_package_photo','name':row['name'],'gtin':gtin,
                     'package_amount':package_amount,'package_unit':package_unit,'photo':photo,
                     'nutrition':values}
            found = db.execute('SELECT data FROM deep_package_labels WHERE snapshot_id=? AND sku=? AND photo_sha256=?',
                               (ident,sku,photo_sha256)).fetchone()
            if found:
                previous = json.loads(found[0])
                fields = ('name','package_amount','package_unit')
                if any(previous[key]!=label[key] for key in fields) or previous['photo']['url']!=photo['url']:
                    raise ValueError('package_label_observation_conflict')
                if not previous['gtin'].strip('0'):
                    payload = label | {'recorded_at':now()}
                    db.execute('UPDATE deep_package_labels SET data=? WHERE snapshot_id=? AND sku=? AND photo_sha256=?',
                               (encoded(payload),ident,sku,photo_sha256))
                    return True
                if previous['gtin'].zfill(14)!=gtin.zfill(14):
                    raise ValueError('package_label_observation_conflict')
                prior = previous.get('nutrition') or {}
                if values is None or all(prior.get(field)==value for field,value in values.items()):
                    return False
                if any(values.get(field)!=value for field,value in prior.items()):
                    raise ValueError('package_label_observation_conflict')
                payload = previous | {'nutrition':label['nutrition'],'nutrition_recorded_at':now()}
                db.execute('UPDATE deep_package_labels SET data=? WHERE snapshot_id=? AND sku=? AND photo_sha256=?',
                           (encoded(payload),ident,sku,photo_sha256))
            else:
                db.execute('INSERT INTO deep_package_labels VALUES (?,?,?,?)',
                           (ident,sku,photo_sha256,encoded(label | {'recorded_at':now()})))
        return True

    def detail_candidates(self, ident, *, retry=False, verify_photos=False, quantity_skus=()):
        checked = self.details(ident)
        source = self.context(ident)['source']
        quantity_to_check = {sku for sku in quantity_skus
                             if retry or not checked.get(sku, {}).get('conditional_price_checked_at')}
        observed = {row['sku']:row['name'] for page in self.pages(ident) for row in page['rows']
                    if row['price_state'] != 'excluded_adult' and row.get('name')
                    and (row['sku'] in quantity_to_check or not unresolved_assortment_variant(source,row,{}))}
        quantity_pending = {sku for sku in quantity_to_check if sku in checked
                            and checked[sku].get('last_attempt_state', checked[sku]['state']) == 'verified'}
        if not retry:
            pending_photos = {sku:name for sku,name in observed.items()
                              if source == 'magnit' and verify_photos and sku in checked
                              and not detail_excluded_adult(checked[sku])
                              and pending_gallery_urls(checked[sku])}
            return pending_photos | {
                sku:name for sku,name in observed.items()
                if sku not in checked or (not detail_excluded_adult(checked[sku])
                    and (sku in quantity_pending or verify_photos and 'photo_observation' not in checked[sku]))}
        unresolved = (sku for sku, detail in checked.items()
                      if sku in observed and not detail_excluded_adult(detail)
                      and (sku in quantity_skus or detail_needs_card_retry(detail)
                           or verify_photos and not (snapshot_photo_working(source,detail.get('photo_observation'))
                               and detail_field_matches_variant(detail,detail['photo_observation'].get('checked_at')))))
        return {sku:observed[sku] for sku in sorted(unresolved,key=lambda sku:(
            checked[sku].get('last_attempt_state') != 'card_read_failed', checked[sku]['observed_at']))}

    def record_detail(self, ident, sku, evidence, stamp):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT observed_at,data FROM deep_snapshot_details WHERE snapshot_id=? AND sku=?',
                               (ident,sku)).fetchone()
            if found and found[0] >= stamp:
                return
            previous = json.loads(found[1]) if found else {}
            state = evidence['state']
            payload = dict(evidence, last_attempt_state=state)
            observation = payload.pop('stock_observation',None)
            conditional_price = payload.pop('conditional_price_observation', None)
            native_nutrition_state = payload.pop('native_nutrition_state', None)
            manufacturer_varies = payload.pop('manufacturer_varies', False)
            conflicts = dict(previous.get('last_conflicts') or {})
            if found and previous.get('last_attempt_state') in DETAIL_IDENTITY_REJECTIONS:
                conflicts.setdefault('identity', {'observed_at':found[0], 'state':previous['last_attempt_state']})
            if state in DETAIL_IDENTITY_REJECTIONS:
                conflicts['identity'] = {'observed_at':stamp, 'state':state}
            elif state == 'verified' and (identity := conflicts.get('identity')) and not identity.get('matched_again_at'):
                conflicts['identity'] = identity | {'matched_again_at':stamp}
            matched_at = conflicts.get('identity', {}).get('matched_again_at')
            categories = evidence.get('category_ids') or []
            nutrition = evidence.get('nutrition')
            if categories:
                payload['category_observed_at'] = stamp
            if nutrition:
                payload['nutrition_observed_at'] = stamp
            if evidence.get('nutrition_blocks_conflict'):
                conflicts['nutrition_blocks'] = {'observed_at':stamp}
            payload.pop('nutrition_blocks_conflict', None)
            if previous.get('state') == 'verified':
                payload = previous | {'last_attempt_state':state}
                payload.pop('last_failure_reason', None)
                if reason := evidence.get('last_failure_reason'):
                    payload['last_failure_reason'] = reason
                earlier_categories = previous.get('category_ids') or []
                if categories and not earlier_categories:
                    payload.update(category_ids=categories,category_observed_at=stamp)
                elif categories and set(categories) != set(earlier_categories):
                    conflicts['categories'] = {'observed_at':stamp,'category_ids':categories}
                elif categories and 'categories' in conflicts and 'matched_again_at' not in conflicts['categories']:
                    conflicts['categories'] = conflicts['categories'] | {'matched_again_at':stamp}
                if categories and set(categories) == set(earlier_categories) and matched_at:
                    payload['category_observed_at'] = stamp
                earlier = previous.get('nutrition') or {}
                if nutrition:
                    changed = sorted(field for field in earlier.keys() & nutrition.keys()
                                     if earlier[field] != nutrition[field])
                    if changed:
                        conflicts['nutrition'] = {'observed_at':stamp,'nutrition':nutrition,'changed_fields':changed}
                    elif earlier.keys() <= nutrition.keys():
                        if nutrition != earlier or matched_at and (previous.get('nutrition_observed_at') or '') < matched_at:
                            payload.update(nutrition=nutrition,nutrition_observed_at=stamp)
                        for field in ('nutrition','nutrition_blocks'):
                            if field in conflicts and 'matched_again_at' not in conflicts[field]:
                                conflicts[field] = conflicts[field] | {'matched_again_at':stamp}
            if state=='verified' and isinstance(evidence.get('verified_name'),str):
                payload.update(verified_name=evidence['verified_name'],name_observed_at=stamp)
                if manufacturer_varies is True:
                    payload['manufacturer_variation_observed_at'] = stamp
                if native_nutrition_state in NATIVE_NUTRITION_CHECK_STATES:
                    payload['native_nutrition_check'] = {'state': native_nutrition_state, 'observed_at': stamp}
                if 'conditional_price_observation' in evidence:
                    payload['conditional_price_checked_at'] = stamp
                    if conditional_price is None:
                        payload.pop('conditional_price_observation', None)
                    else:
                        payload['conditional_price_observation'] = conditional_price
                if (isinstance(observation,dict) and observation.get('evidence')=='magnit_exact_pdp'
                        and observation.get('availability') in {'available','unavailable'}):
                    payload['stock_observation'] = observation | {'observed_at':stamp}
                if 'photo_gallery' in evidence:
                    payload['photo_gallery'] = evidence['photo_gallery']
                    if observations := payload.get('photo_gallery_observations'):
                        payload['photo_gallery_observations'] = {
                            url:observations[url] for url in evidence['photo_gallery']['urls'] if url in observations
                        }
                else:
                    payload.pop('photo_gallery',None)
                    payload.pop('photo_gallery_observations',None)
            if 'photo_observation' in evidence:
                update_detail_photo(payload,evidence['photo_observation'])
            if conflicts:
                payload['last_conflicts'] = conflicts
            db.execute('INSERT OR REPLACE INTO deep_snapshot_details VALUES (?,?,?,?)',
                       (ident,sku,stamp,encoded(payload)))

    def record_gallery_photo(self, ident, sku, gallery, photo, *, gallery_url=None):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT data FROM deep_snapshot_details WHERE snapshot_id=? AND sku=?',
                               (ident,sku)).fetchone()
            detail = json.loads(found[0]) if found else {}
            if (detail.get('photo_gallery')!=gallery
                    or not detail_field_matches_variant(detail,gallery['observed_at'])
                    or (photo.get('state')=='working' and photo.get('url') not in gallery['urls'])):
                return False
            if gallery_url is None:
                update_detail_photo(detail,photo)
            else:
                if (detail.get('last_attempt_state')!='verified' or gallery_url not in gallery['urls']
                        or photo['state']=='working' and photo.get('url')!=gallery_url):
                    return False
                observations = detail.setdefault('photo_gallery_observations',{})
                previous = observations.get(gallery_url) or {}
                if (photo['checked_at'] <= previous.get('checked_at','')
                        or photo['state']=='unverified' and previous.get('state')=='working'):
                    return False
                observations[gallery_url] = photo
            db.execute('UPDATE deep_snapshot_details SET data=? WHERE snapshot_id=? AND sku=?',
                       (encoded(detail),ident,sku))
        return True

    def manifest(self, ident, *, clock=None, price_max_age_seconds=PRICE_MAX_AGE_SECONDS,
                 stock_max_age_seconds=STOCK_MAX_AGE_SECONDS, variant_witnesses=None):
        from .catalog_category_fields import reuse_summary, snapshot_field_evidence

        context = self.context(ident)
        pages = self.pages(ident)
        listing, all_rows, ids = snapshot_listing_manifest(context, pages)
        details = {sku: detail for sku, detail in self.details(ident).items() if sku in ids}
        newest = latest_listing_rows(pages)
        rows = {sku:row for sku,(_,row) in newest.items()}
        assorted_skus = {sku for sku, (_, row) in newest.items()
                         if unresolved_assortment_variant(context['source'],row,details.get(sku,{}))}
        manufacturer_unspecified_skus = {sku for sku in assorted_skus
                                         if manufacturer_unspecified(rows[sku],details.get(sku,{}))}
        by_category = defaultdict(set)
        categorized = set()
        for row in all_rows:
            for category in row.get('category_ids') or ():
                by_category[category].add(row['sku'])
                categorized.add(row['sku'])
        uncategorized = ids - categorized
        detail_memberships = {sku: set(detail['category_ids']) for sku, detail in details.items()
                              if detail.get('category_ids')
                              and detail_field_matches_variant(detail,detail.get('category_observed_at'))}
        detail_categories = Counter(category for categories in detail_memberships.values() for category in categories)
        detail_nutrition = {sku for sku, detail in details.items()
                            if sku not in assorted_skus and detail.get('nutrition')}
        full_kbju = {sku for sku in detail_nutrition if kbju_complete(details[sku]['nutrition'])}
        detail_conflicts = {sku: unresolved_detail_conflicts(detail) for sku, detail in details.items()}
        category_conflicts = {sku for sku, fields in detail_conflicts.items() if 'categories' in fields}
        nutrition_conflicts = {sku for sku, fields in detail_conflicts.items() if fields & {'nutrition','nutrition_blocks'}}
        identity_conflicts = {sku for sku, fields in detail_conflicts.items() if 'identity' in fields}
        confirmed_detail_kbju = {sku for sku in full_kbju - nutrition_conflicts
                                 if detail_field_matches_variant(details[sku],details[sku].get('nutrition_observed_at'))}
        published_counts = [p['category_counts'] for p in pages if p['category_counts'] is not None]
        expected_categories = published_counts[0] if published_counts and all(x==published_counts[0] for x in published_counts) else None
        category_ids = sorted(by_category.keys() | (expected_categories or {}).keys())
        clock = clock or datetime.now(timezone.utc)
        counts = Counter(row['price_state'] for _, row in newest.values())
        fresh = {'price': Counter(), 'stock': Counter()}
        catalog_availability = Counter()
        conditional_prices = Counter()
        quantity_prices_unknown_loyalty = Counter()
        priced, stock, exact_names = set(), set(), set()
        nutrition_bases = {}
        nutrition_states, resolved_nutrition = Counter(), {}
        native_nutrition_checks = Counter()
        variant_conflicts = self.photo_variant_conflicts(rows) if context['source']=='magnit' else {}
        package_labels = self.package_labels(ident,variant_conflicts=variant_conflicts)
        package_comparisons = Counter()
        package_conflicts = 0
        package_identities = 0
        package_identity_conflicts = 0
        provenance, reused = snapshot_field_evidence(self, ident, context, rows, details, clock)
        photo_witnesses = {} if variant_witnesses is not None else None
        photo_fields = snapshot_photo_fields(context['source'], rows, details, reused, variant_conflicts,
                                             witnesses=photo_witnesses)
        photo_states = Counter(evidence['state'] for evidence in photo_fields.values())
        photos = {sku for sku, evidence in photo_fields.items() if evidence['state']=='confirmed'} - assorted_skus
        for sku, (page, row) in newest.items():
            if price_matches_snapshot(row, context):
                priced.add(sku)
            if row.get('availability') in {'available','unavailable'}:
                stock.add(sku)
            detail = details.get(sku) or {}
            quote = snapshot_conditional_price(row, context, detail, clock, price_max_age_seconds)
            if quote:
                prices = quantity_prices_unknown_loyalty if quote['requires_loyalty'] is None else conditional_prices
                prices[quote['freshness']['state']] += 1
            fields = row_freshness(page,row,context,clock,price_max_age_seconds,stock_max_age_seconds,detail=detail)
            for field in fresh:
                fresh[field][fields[field]['state']] += 1
            catalog_availability[fields['stock']['availability']] += 1
            if sku in assorted_skus:
                if variant_witnesses is not None:
                    variant_witnesses[sku] = {'row': row, 'photos': {}, 'identity_conflict': True,
                                              'variant_unresolved': True}
                continue
            if context['source'] == 'magnit' and row.get('name') and row.get('price_state') != 'excluded_adult':
                native_nutrition_checks[native_nutrition_check(row, detail)['state']] += 1
            package = pictured_package_evidence(context['source'],row,detail,package_labels.get(sku))
            package_identities += int('pictured_package_identity' in package)
            package_identity_conflicts += int('conflicting_package_identities' in package)
            package_conflicts += int('conflicting_package_labels' in package)
            if label := package.get('pictured_package_nutrition'):
                package_comparisons[label['branch_comparison']['state']] += 1
            if exact_detail_name(row,detail):
                exact_names.add(sku)
            listing_label = (row.get('offer') or {}).get('nutrition')
            if sku in confirmed_detail_kbju:
                nutrition_bases[sku] = detail['nutrition']['basis']
            elif sku not in nutrition_conflicts and kbju_complete(listing_label):
                nutrition_bases[sku] = listing_label['basis']
            elif sku in reused and 'nutrition' in reused[sku]:
                nutrition_bases[sku] = reused[sku]['nutrition']['value']['basis']
            if sku in reused and 'exact_name' in reused[sku]:
                exact_names.add(sku)
            resolved = snapshot_nutrition_evidence(row,page,detail,package,reused.get(sku,{}))
            nutrition_states[resolved['state']] += 1
            if 'values' in resolved:
                resolved_nutrition[sku] = resolved['values']['basis']
            if variant_witnesses is not None:
                direct = (detail.get('nutrition') if exact_detail_name(row, detail)
                          and detail_field_matches_variant(detail, detail.get('nutrition_observed_at')) else None)
                package_identity = package.get('pictured_package_identity') or {}
                gtins = {code.zfill(14) for code in (listing_gtin(row), package_identity.get('gtin')) if code}
                variant_witnesses[sku] = {
                    'row': row, 'observed_at': page['observed_at'], 'price': fields['price'],
                    'quantity_price': quote, 'stock': fields['stock'], 'nutrition': resolved,
                    'nutrition_checks': (direct, (row.get('offer') or {}).get('nutrition')),
                    'exact_name': sku in exact_names, 'photos': photo_witnesses.get(sku, {}),
                    'gtins': gtins,
                    'identity_conflict': sku in identity_conflicts or 'conflicting_package_identities' in package,
                }
        resolved_bases = Counter(resolved_nutrition.values())
        freshness = freshness_policy(clock, price_max_age_seconds, stock_max_age_seconds)
        freshness.update({field: {state: counts[state] for state in ('fresh', 'stale', 'expired', 'unknown')}
                          for field, counts in fresh.items()})
        freshness['catalog_availability'] = {state:catalog_availability[state] for state in
                                              ('available','unavailable','unknown')}
        return {'id':ident,'source':context['source'],'store_id':context['store']['id'],'channel':context['channel'],
            'zone':context['zone'],'schema':context['schema'],'sort':context['sort'],'start':context['started_at'],
            **{key:context[key] for key in ('menu_sha256','menu_observed_at','menu_first_observed_at') if key in context},
            'first_observed_at':min((p['observed_at'] for p in pages),default=None),
            'end':max((p['observed_at'] for p in pages),default=None),'source_revision':context['source_revision'],
            **listing,
            'resume_boundary_checks':[
                check | {'variants_rechecked':'ordered_variants_sha256' in check}
                for page in pages if (check := page.get('resume_boundary'))],
            'prefix_transition_checks':[p['prefix_transition'] for p in pages if p.get('prefix_transition')],
            'missing_category_count':len(uncategorized),'category_tree_observed':expected_categories is not None,
            'categories':[{'category':c,'expected':(expected_categories or {}).get(c),'observed_unique_skus':len(by_category[c])}
                          for c in category_ids],
            'overlapping_category_memberships':sum(map(len,by_category.values()))-len(categorized),
            'price_states':dict(counts), 'verified_priced_skus':len(priced),
            'conditional_price_coverage':{'confirmed':conditional_prices['fresh'], 'total':counts['quantity_required'],
                                          'stale':conditional_prices['stale'], 'expired':conditional_prices['expired']},
            'quantity_prices_unknown_loyalty': {state:quantity_prices_unknown_loyalty[state]
                                                for state in ('fresh','stale','expired')},
            'field_coverage':catalog_field_coverage(ids,reported_total=listing['reported_total'],price=priced,availability=stock,
                nutrition=nutrition_bases,exact_name=exact_names,working_photo=photos),
            **({'exact_photo_evidence':{state:photo_states[state] for state in ('cross_sku_shared_photo','variant_conflict')}}
               if context['source']=='magnit' else {}),
            'nutrition_evidence':{
                'confirmed':len(resolved_nutrition),'total':len(ids),
                **{state:nutrition_states[state] for state in ('catalog_only','package_only','agree','conflicting')},
                'unknown':len(ids)-len(resolved_nutrition)-nutrition_states['conflicting'],
                'bases':{basis:resolved_bases[basis] for basis in ('100g','100ml')},
                'complete_card':{'confirmed':len(resolved_nutrition.keys() & priced & stock & exact_names & photos),
                                 'total':len(ids)},
            },
            **({'native_nutrition_checks': {state: native_nutrition_checks[state]
                                           for state in (*NATIVE_NUTRITION_CHECK_STATES, 'unknown')}}
               if context['source'] == 'magnit' else {}),
            **({'reused_variant_evidence': reuse_summary(provenance, reused)} if provenance else {}),
            'pictured_package_identity_coverage':{'confirmed':package_identities,'total':len(ids),
                'total_basis':'observed_skus','conflicting_skus':package_identity_conflicts},
            'pictured_package_nutrition_coverage':{'confirmed':sum(package_comparisons.values()),
                'total':len(ids),'total_basis':'observed_skus','branch_comparison':dict(package_comparisons),
                'conflicting_skus':package_conflicts},
            'availability_observed_skus':len({r['sku'] for r in all_rows if r.get('availability') in {'available','unavailable'}}),
            'manufacturer_unspecified_skus':len(manufacturer_unspecified_skus),
            'nutrition_observed_skus':len({r['sku'] for r in all_rows
                                           if r['sku'] not in assorted_skus and r.get('known_nutrition')}),
            'detail_categories':[{'category':c,'expected':None,'observed_unique_skus':count}
                                 for c,count in sorted(detail_categories.items())],
            'detail_observations':{'attempted_skus':len(details),
                'unresolved_assortment_skus':len(assorted_skus),
                'verified_cards':sum(sku not in assorted_skus and detail_field_matches_variant(d,d.get('name_observed_at'))
                                     for sku, d in details.items()),
                'category_observed_skus':len(detail_memberships),
                'category_missing_after_enrichment_skus':len(uncategorized - detail_memberships.keys()),
                'overlapping_category_memberships':detail_categories.total()-len(detail_memberships),
                'nutrition_observed_skus':len(detail_nutrition),
                'full_kbju_skus':len(full_kbju),
                'unresolved_conflict_skus':len(category_conflicts | nutrition_conflicts | identity_conflicts),
                'unresolved_category_conflict_skus':len(category_conflicts),
                'unresolved_nutrition_conflict_skus':len(nutrition_conflicts),
                'unresolved_identity_conflict_skus':len(identity_conflicts),
                'full_kbju_without_conflicts_skus':len(confirmed_detail_kbju)},
            'freshness':freshness}

    def trace(self, ident, sku, query=None, *, clock=None, price_max_age_seconds=PRICE_MAX_AGE_SECONDS,
              stock_max_age_seconds=STOCK_MAX_AGE_SECONDS):
        from .catalog_category_fields import snapshot_field_evidence

        clock = clock or datetime.now(timezone.utc)
        policy = freshness_policy(clock, price_max_age_seconds, stock_max_age_seconds)
        context = self.context(ident)
        pages = self.pages(ident)
        record = self.latest_listing(ident,sku,pages=pages)
        if not record:
            return {'snapshot_id':ident,'sku':sku,'state':'not_observed_in_snapshot','stock_inference':False,
                    'freshness':policy | row_freshness({}, {'price_state':'not_observed'}, context, clock,
                                                       price_max_age_seconds, stock_max_age_seconds)}
        page,row=record
        detail = self.details(ident,sku).get(sku)
        source = context['source']
        check_photo = source=='magnit' and native_exact_photo(source,row,detail or {}) is not None
        if not check_photo:
            provenance,reused = snapshot_field_evidence(self,ident,context,{sku:row},{sku:detail},clock)
            check_photo = source=='magnit' and 'photo' in reused.get(sku,{})
        photo_evidence = {'state':'unknown'}
        variant_conflicts = None
        if check_photo:
            newest = latest_listing_rows(pages)
            rows = {key:listing for key,(_,listing) in newest.items()}
            details = self.details(ident)
            detail = details.get(sku)
            provenance,reused = snapshot_field_evidence(self,ident,context,rows,details,clock)
            variant_conflicts = self.photo_variant_conflicts(rows)
            photo_evidence = snapshot_photo_fields(source,rows,details,reused,variant_conflicts).get(sku,photo_evidence)
        package_projection = pictured_package_evidence(context['source'],row,detail or {},
            self.package_labels(ident,sku,variant_conflicts=variant_conflicts).get(sku))
        fields = row_freshness(page,row,context,clock,price_max_age_seconds,stock_max_age_seconds,detail=detail)
        conditional = snapshot_conditional_price(row, context, detail or {}, clock, price_max_age_seconds)
        conditional_key = ('quantity_price_unknown_loyalty' if conditional and conditional['requires_loyalty'] is None
                           else 'verified_quantity_price')
        verified_price = price_matches_snapshot(row, context)
        search_match = None
        if query and verified_price:
            offer = Offer.model_validate(dict(row['offer'], observed_at=page['observed_at']))
            search_match = relevance(offer, SearchRequest(query=query))
        if row.get('price_state') == 'priced' and not verified_price:
            state = 'price_context_unverified'
        elif fields['price']['state'] == 'unknown':
            state = 'no_comparable_price'
        elif fields['price']['state'] != 'fresh':
            state = 'price_' + fields['price']['state']
        elif search_match is False:
            state = 'query_filter'
        else:
            state = 'comparable_price'
        assorted = unresolved_assortment_variant(context['source'],row,detail or {})
        variant_state = ('manufacturer_unspecified' if manufacturer_unspecified(row,detail or {})
                         else 'assortment_unspecified')
        resolved = (snapshot_nutrition_evidence(row,page,detail or {},package_projection,reused.get(sku,{}))
                    if not assorted else {'state':'unknown'})
        if assorted and detail:
            variant_fields = {'verified_name','name_observed_at','nutrition','nutrition_observed_at',
                              'native_nutrition_check','photo_observation','photo_gallery','photo_gallery_observations'}
            detail = {key: value for key, value in detail.items() if key not in variant_fields}
            if 'last_conflicts' in detail:
                detail['last_conflicts'] = {key: value for key, value in detail['last_conflicts'].items()
                                            if key not in {'nutrition','nutrition_blocks'}}
        elif detail and context['source'] == 'magnit':
            detail = detail | {'native_nutrition_check': native_nutrition_check(row, detail)}
        return {'snapshot_id':ident,'sku':sku,'source_offset':page['offset'],'observed_at':page['observed_at'],
                'listing_category_ids':row.get('category_ids') or [],
                **({'category_listing':page['category_echo']} if page.get('category_echo') else {}),
                **({'published_quantity_price':row['published_quantity_price']} if row.get('published_quantity_price') else {}),
                **({conditional_key:conditional} if conditional else {}),
                **package_projection,
                'nutrition_evidence':resolved,
                **({'reused_variant_evidence': (provenance | reused[sku])}
                   if not assorted and sku in reused else {}),
                **({'exact_photo_evidence':{'state':'unknown'} if assorted else photo_evidence} if source=='magnit' else {}),
                **({'variant_state':variant_state} if assorted else {}),
                'detail_observation':detail,
                'name':row['name'],'normalization_state':row['price_state'],'matches_query':search_match,
                'state':state,'stock_inference':False,'price_scope':'same_branch_online_catalog',
                'freshness':policy | fields}
