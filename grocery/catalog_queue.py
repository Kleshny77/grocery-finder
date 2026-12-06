"""Persistent cursors, not cached claims of complete assortments."""
from collections import Counter
import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from uuid import uuid4
from urllib.parse import urlencode
from .bristol import CATEGORY_SCOPE as BRISTOL_CATEGORY_SCOPE, food_menu_fingerprint
from .catalog_progress import CatalogProgress, amwine_nutrition_record, observation_day, card_observed_time
from .lenta_catalog import (PRICE_CONTEXT as LENTA_CATEGORY_PRICE_CONTEXT, UNREADABLE_CATEGORY_STOPS,
                            category_cursor as lenta_category_cursor, category_id as lenta_category_id,
                            category_read_evidence as lenta_category_read_evidence, next_unread_category)
from .lenta import BASE as LENTA_BASE, PICKUP_CHANNEL as LENTA_PICKUP_CHANNEL, catalog_params as lenta_catalog_params
from .fixprice import FOOD_CATEGORY_ID as FIXPRICE_FOOD_CATEGORY_ID, FOOD_ROOT as FIXPRICE_FOOD_ROOT
from .globus_queue import (SCOPE as GLOBUS_CATEGORY_SCOPE, cursor_scope as globus_cursor_scope,
                           menu_projection as globus_menu_projection, status_cards as globus_status_cards,
                           validate_batch as validate_globus_batch)
from .kb_mobile import CATEGORY_SCOPE as KB_CATEGORY_SCOPE, CITY as KB_CITY, PAGE_SIZE as KB_PAGE_SIZE, usable_category_manifest
from .magnolia_categories import (BASE as MAGNOLIA_BASE, CATEGORY_SCOPE as MAGNOLIA_CATEGORY_SCOPE,
                                 category_path as magnolia_category_path)
from .preferences import sales_scope_allowed, source_policy
from .ranking import normalized_address
from .normalize import assorted_product, clean, distance
from .ozon_card_fields import delivery_batch as ozon_delivery_batch
from .perekrestok_progress import (MENU_CANDIDATE_SCOPE as PEREKRESTOK_MENU_CANDIDATE,
                                   SOURCE as PEREKRESTOK, SCOPE as PEREKRESTOK_CATEGORY_SCOPE,
                                   category_cursor_scope as perekrestok_cursor_scope, category_request,
                                   menu_candidate_cursor_scope as perekrestok_candidate_scope,
                                   refresh_anchor as perekrestok_refresh_anchor)
from .product_media import verified_photo, winelab_image_sku
from .winelab import exact_title as winelab_exact_title, published_stock_state

DIXY_EMPTY_SWEEP_FIRST_DELAY = 3600
DIXY_EMPTY_SWEEP_MAX_DELAY = 6 * 3600
CURSOR_FAILURE_COOLDOWN = 15 * 60
DIXY_STORE_CHANNELS = frozenset({'dixy_http_store', 'dixy_web_store'})
FIXPRICE_CATEGORY_SCOPE = 'published_product_category'
FIXPRICE_LEGACY_DAIRY = (2005, 'produkty-i-napitki/molochnye-produkty')
FIXPRICE_FOOD_LEAF_PATH = re.compile(r'produkty-i-napitki(?:/[a-z0-9][a-z0-9-]*)+')

def cursor_channel(state):
    return state.get('sales_channel') or (
        'delivery_catalog' if state.get('selected_address') else
        'dixy_delivery_index' if state.get('fulfillment')=='delivery_candidate' else
        'dixy_web_store' if state['source']=='dixy' and state.get('fulfillment')=='pickup' else 'direct')


def x5_access_retry_after(state, error, stamp):
    """Keep a typed X5 access stop durable across all its address cursors."""
    failure = state.get('read_failure')
    if (state.get('source') != 'pyaterochka' or cursor_channel(state) != 'direct'
            or not isinstance(failure,dict) or failure.get('stage') not in {'detail','boundary','index'}
            or not isinstance(error,str) or failure.get('code') != error):
        return 0
    status = failure.get('http_status')
    publisher = failure.get('retry_after')
    valid_publisher = type(publisher) in (int,float) and math.isfinite(publisher) and publisher >= 0
    if (not (type(status) is int and status in {401,403,429}) and not valid_publisher
            and error not in {'access_check','needs_login','http_forbidden','rate_limited'}):
        return 0
    return max(stamp + CURSOR_FAILURE_COOLDOWN, publisher if valid_publisher else 0)


def x5_window_details(state, result, clock):
    """Only exact address-window metadata may seed the independent detail ledger."""
    from .x5 import x5_detail_identity
    from .market import variant_name_tokens

    if (state.get('source') != 'pyaterochka' or cursor_channel(state) != 'direct'
            or result is None or result.source != 'pyaterochka' or result.cache_hit
            or result.status not in {'ok','partial'} or result.read_method not in {'api','native_browser'}):
        return []
    store = state.get('store') or {}
    if not any(actual.id == store.get('id')
            and normalized_address(actual.address) == normalized_address(store.get('address'))
            and actual.latitude == store.get('latitude') and actual.longitude == store.get('longitude')
            for actual in result.stores):
        return []
    ids = processed_ids(state)
    anchors = state.get('x5_detail_anchors')
    observations = state.get('x5_detail_observations') or {}
    if (not isinstance(anchors,dict) or not isinstance(observations,dict)
            or len(ids) != len(set(ids)) or not anchors.keys() <= set(ids)):
        return []
    rows = []
    for sku, anchor in anchors.items():
        identity = x5_detail_identity(anchor)
        listed = card_observed_time(anchor.get('listed_at')) if isinstance(anchor,dict) else None
        if (identity is None or identity[0] != sku or anchor.get('store_id') != store.get('id')
                or anchor.get('listing_url') != f"https://5d.5ka.ru/api/catalog/v3/stores/{store['id']}/search"
                or listed is None or not 0 <= clock-listed <= 300):
            continue
        detail = observations.get(sku)
        observed = card_observed_time(detail.get('observed_at')) if isinstance(detail,dict) else None
        if (not isinstance(detail,dict) or observed is None or not listed <= observed <= clock
                or detail.get('identity') != list(identity)
                or detail.get('source_url') != f"https://5d.5ka.ru/api/catalog/v2/stores/{store['id']}/products/{sku}"
                or detail.get('state') not in {'verified','read_failed','context_unverified','variant_unverified'}):
            detail, observed = None, None
        elif detail['state'] == 'verified':
            title = detail.get('verified_name')
            package = anchor['amount'], anchor['amount_unit']
            from .normalize import amount_from_name
            if (not isinstance(title,str) or amount_from_name(title) != package
                    or variant_name_tokens(title,package) != variant_name_tokens(anchor['name'],package)):
                detail, observed = None, None
        if detail is not None:
            detail = x5_detail_value(anchor,detail,clock)
            observed = card_observed_time(detail.get('observed_at')) if detail else None
        identity_key = hashlib.sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()
        rows.append((sku,identity_key,listed,anchor,observed,detail))
    return rows


def x5_detail_value(anchor, detail, clock, *, after_listing=True):
    """Normalize only product fields bound to one exact anchor, never trade data."""
    from .x5 import x5_detail_identity
    from .market import variant_name_tokens
    from .models import Nutrition
    from .normalize import amount_from_name
    from .product_media import verified_photo

    identity = x5_detail_identity(anchor)
    listed = card_observed_time(anchor.get('listed_at')) if isinstance(anchor,dict) else None
    observed = card_observed_time(detail.get('observed_at')) if isinstance(detail,dict) else None
    if (identity is None or not isinstance(anchor.get('store_id'),str) or listed is None or observed is None
            or observed > clock or after_listing and observed < listed
            or detail.get('identity') != list(identity)
            or detail.get('source_url') != f"https://5d.5ka.ru/api/catalog/v2/stores/{anchor['store_id']}/products/{identity[0]}"
            or detail.get('state') not in {'verified','read_failed','context_unverified','variant_unverified'}):
        return None
    result = {key:detail[key] for key in ('identity','source_url','state','observed_at')}
    for key in ('fields_checked','fields_retry'):
        if key in detail:
            if type(detail[key]) is not bool:
                return None
            result[key] = detail[key]
    if detail['state'] != 'verified':
        return result
    title = detail.get('verified_name')
    package = anchor['amount'], anchor['amount_unit']
    if (not isinstance(title,str) or amount_from_name(title) != package
            or variant_name_tokens(title,package) != variant_name_tokens(anchor['name'],package)):
        return None
    result['verified_name'] = title
    if detail.get('nutrition') is not None:
        try:
            label = Nutrition.model_validate(detail['nutrition'],strict=True)
        except (TypeError,ValueError):
            return None
        values = [getattr(label,key) for key in ('kcal','protein','fat','carbs','fiber')]
        if (label.basis not in {'100g','100ml'} or not any(value is not None for value in values)
                or any(value is not None and not math.isfinite(value) for value in values)):
            return None
        result['nutrition'] = label.model_dump(exclude_none=True)
        from .catalog_labels import X5_BASIS_URL
        basis_url = detail.get('basis_source_url')
        if label.basis == '100g' and isinstance(basis_url,str) and X5_BASIS_URL.fullmatch(basis_url):
            result['basis_source_url'] = basis_url
    if detail.get('photo') is not None:
        photo = verified_photo('pyaterochka',detail['photo'])
        checked = card_observed_time(photo.get('checked_at')) if photo else None
        if photo is None or checked is None or checked > clock:
            return None
        result['photo'] = photo
    return result


def x5_field_due(value):
    detail = value.get('detail') or {}
    state = detail.get('state','pending')
    if state not in {'pending','read_failed','verified'}:
        return None
    if state=='verified' and detail.get('fields_checked') is True and not detail.get('fields_retry'):
        return None
    due = 0
    if state=='read_failed' or detail.get('fields_retry') is True:
        observed = card_observed_time(detail.get('observed_at'))
        if observed is not None:
            due = observed + CURSOR_FAILURE_COOLDOWN
    if value.get('last_attempt_state')=='read_failed' and type(value.get('last_attempt_at')) in (int,float):
        due = max(due,value['last_attempt_at']+CURSOR_FAILURE_COOLDOWN)
    return due


def cursor_in_sales_scope(row):
    source = row['source']
    return sales_scope_allowed(source, cursor_channel({'source':source, **(row.get('state') or {})}))


def cursor_position(state, *, following=False):
    if 'page' in state:
        page=state['next_page'] if following else state['page']
        detail=state.get('next_detail_offset' if following else 'detail_offset',0)
        return [page-1,detail] if page is not None else None
    return state.get('next_offset') if following else state.get('offset',0)


def processed_ids(state):
    return state.get('initial_processed_ids',state.get('processed_product_ids',state.get('product_ids',[])))


def kb_city_category_depth(state, result, stamp):
    """Keep the published city count out of the verified branch price passes."""
    meta = state.get('kb_city_category')
    if (state.get('scope') != KB_CATEGORY_SCOPE or not isinstance(meta,dict) or result is None
            or result.source != 'krasnoe_beloe' or result.cache_hit or cursor_channel(state) != 'direct'
            or result.browser_evidence.get('city_category') != {k:v for k,v in meta.items() if k != 'ids'}):
        return None
    category, title = meta.get('category_id'), meta.get('title')
    ids, total, pages = meta.get('ids'), meta.get('total'), meta.get('pages_read')
    candidates = state.get('kb_products')
    observed = card_observed_time(meta.get('observed_at'))
    complete = meta.get('complete')
    if (type(category) is not int or category <= 0 or not isinstance(title,str) or not title.strip()
            or type(meta.get('city_id')) is not int or meta['city_id'] != KB_CITY
            or observed is None or not 0 <= stamp-observed <= 300 or observation_day(observed) != state.get('kb_manifest_day')
            or type(total) is not int or not isinstance(ids,list) or not 0 <= len(ids) <= total
            or not all(isinstance(sku,str) and re.fullmatch(r'[0-9]+',sku) for sku in ids)
            or len(ids) != len(set(ids)) or not isinstance(candidates,list)
            or ids != [product.get('product_id') if isinstance(product,dict) else None for product in candidates]
            or type(pages) is not int or pages != max(1,math.ceil(len(ids)/KB_PAGE_SIZE))
            or type(complete) is not bool or complete != (meta.get('head_verified') is True)
            or complete and len(ids) != total):
        return None
    return dict(source=state['source'],store={'id':f'kb-city:{KB_CITY}','name':'Красное & Белое · Москва','address':'Москва'},
        channel='direct',query=state['query'],scope='published_city_category',ids=ids,offset=0,
        next_offset=None if complete else len(ids),total=total,complete=complete,
        error=meta.get('stop_reason') if not complete else None,pages_read=pages,observed_at=observed,
        pass_context=str(category),published_category={'category_id':category,'title':title,'city_id':KB_CITY,
                                                       'head_verified':complete})


def kb_lookup_depths(state, row, processed, position, following, stamp, pages_read, result):
    """Project one city lookup into separate mobile-store evidence in the same commit."""
    from .kb_availability import matching_availability, product_variant

    channel = cursor_channel(state)
    store_prices = {}
    branch_cards = {}
    variants = {}
    if result is not None and not result.cache_hit and result.source=='krasnoe_beloe':
        if channel=='direct' and result.status in {'ok','partial'} and result.read_method=='api':
            branch_cards = state.get('kb_batch_cards') or {}
            if branch_cards:
                variants = {product['product_id']:product_variant(product) for product in state['kb_products']}
        for offer in (*result.offers, *result.catalog_price_evidence):
            if (offer.source=='krasnoe_beloe' and offer.sales_channel==channel and offer.store
                    and offer.store_context_verified and offer.fulfillment=='pickup' and not offer.cache_hit
                    and not offer.price_is_reference_only and math.isfinite(offer.price_rub) and offer.price_rub>0):
                store_prices[(offer.store.id,offer.catalog_product_id)] = offer
    depths = []
    for code, store in state['kb_targets'].items():
        statuses = state.get('kb_batch_outcomes',{}).get(code,{})
        prices, gaps, cards = {}, {}, {}
        for sku in processed:
            card = branch_cards.get(code,{}).get(sku)
            if sku in statuses and matching_availability(
                card, sku, store['id'], store.get('address'), variants.get(sku), mobile_shop_id=code
            ):
                cards[sku] = card
            offer = store_prices.get((store['id'],sku))
            if (sku in statuses and statuses[sku] is None and offer
                    and normalized_address(offer.store.address)==normalized_address(store['address'])):
                prices[sku] = offer.model_dump(include={'catalog_product_id','name','amount','amount_unit',
                    'price_rub','price_basis','observed_at','sales_channel','url'},mode='json')
            else:
                gaps[sku] = statuses.get(sku) or 'price_evidence_missing'
        depths.append(dict(source=state['source'],store=store,channel=channel,query=state['query'],
            ids=processed,offset=position,next_offset=following,total=None,scope=state['scope'],
            complete=row['status']=='complete',error=row['last_error'],pages_read=pages_read,
            observed_at=stamp,sku_prices=prices,sku_price_gaps=gaps,sku_card_observations=cards,
            pass_context=state['kb_scope_key']+':'+state['kb_selection_key']))
    return {'pages_read':pages_read,'branch_depths':depths}


def dixy_price_article(state, offer):
    store = state['store']
    channel = 'direct' if cursor_channel(state)=='dixy_http_store' else 'dixy_web_store'
    read = offer.metrics.get('catalog_read')
    article = read.get('network_index_article') if isinstance(read, dict) else None
    if (not isinstance(article, str) or not article or offer.source!='dixy' or offer.sales_channel!=channel
            or offer.fulfillment!='pickup' or not offer.store_context_verified or not offer.store
            or offer.store.id!=store['id'] or normalized_address(offer.store.address)!=normalized_address(store['address'])
            or offer.price_is_reference_only or offer.cache_hit or not math.isfinite(offer.price_rub)
            or offer.price_rub<=0):
        return None
    return article


def dixy_retry_result(state, result, candidates, since):
    """Keep only an exact, addressed price read during the current retry."""
    if result.source != 'dixy' or result.status not in {'ok','partial'} or result.cache_hit or result.read_method == 'access_check':
        return result.model_copy(update={'offers': [], 'catalog_price_evidence': []})
    until = time.time()

    def verified(offer):
        if dixy_price_article(state, offer) not in candidates:
            return False
        try:
            observed = datetime.fromisoformat(offer.observed_at)
            return observed.tzinfo is not None and since <= observed.timestamp() <= until
        except (OverflowError, OSError, TypeError, ValueError):
            return False

    return result.model_copy(update={
        'offers': [offer for offer in result.offers if verified(offer)],
        'catalog_price_evidence': [offer for offer in result.catalog_price_evidence if verified(offer)],
    })


def dixy_price_evidence(state, result, verified):
    fields = {'id','catalog_product_id','name','amount','amount_unit','url','sales_channel','observed_at',
              'price_rub','regular_price_rub','price_basis','price_valid_until','price_context_method',
              'requires_loyalty','price_audience','quantity_promotion'}
    evidence = {}
    for offer in (*result.offers, *result.catalog_price_evidence):
        if (article := dixy_price_article(state, offer)) is not None and article in verified:
            evidence[article] = offer.model_dump(include=fields, mode='json', exclude_none=True)
    return evidence


def dixy_address_card_evidence(state, result, processed, observed_at):
    from .dixy import same_address

    channel = cursor_channel(state)
    if (state.get('scope') != 'network_index_then_store_article_prices'
            or result.source != 'dixy' or result.cache_hit or result.status not in {'ok','partial'}
            or (channel, result.read_method) not in {('dixy_http_store','api'), ('dixy_web_store','native_browser')}):
        return None
    store = state['store']
    if not any(loc.id == store['id'] and same_address(loc.address, store.get('address'))
               and loc.latitude == store.get('latitude') and loc.longitude == store.get('longitude')
               for loc in result.stores):
        return None
    cards = state.get('dixy_card_observations')
    if not isinstance(cards,dict):
        return None
    accepted = {}
    for sku in set(processed) & cards.keys():
        card = cards[sku]
        if not isinstance(card,dict):
            continue
        stamp = card_observed_time(card.get('observed_at'))
        if (card.get('sku') == sku and card.get('store_id') == store['id']
                and same_address(card.get('store_address'), store.get('address'))
                and stamp is not None and 0 <= observed_at-stamp <= 300):
            accepted[sku] = card
    return accepted


def price_sku(offer):
    if offer.source == 'fixprice':
        return offer.id
    if offer.source == 'amwine':
        read = offer.metrics.get('catalog_read') or {}
        if not isinstance(read,dict):
            return None
        article = read.get('retailer_article') if read.get('scope') in {'branch_product_card','published_category'} else None
        return article if isinstance(article,str) and article else None
    return offer.catalog_product_id


def fixprice_cursor_scope(state):
    context = (state.get('fp_pfm'), state.get('fp_page_size'))
    if state.get('scope') == FIXPRICE_CATEGORY_SCOPE:
        context += (FIXPRICE_CATEGORY_SCOPE, state.get('fp_category'), state.get('fp_category_id'))
    return context


def magnolia_cursor_scope(state):
    if state['source'] != 'magnolia' or state.get('scope') != MAGNOLIA_CATEGORY_SCOPE:
        return ()
    category = state.get('magnolia_category') or {}
    path = category.get('path')
    title = category.get('title')
    hierarchy = category.get('path_titles')
    total = state.get('total_index_hits')
    native_id = state.get('magnolia_native_category_id')
    if (not path or magnolia_category_path(path) != path or not isinstance(title, str) or not title
            or not isinstance(hierarchy, list) or not hierarchy or hierarchy[-1] != {'path':path,'title':title}
            or total is not None and (type(total) is not int or total < 0)
            or native_id is not None and (type(native_id) is not int or native_id <= 0)):
        raise ValueError('magnolia_category_context_unverified')
    return MAGNOLIA_CATEGORY_SCOPE, path


def bristol_cursor_scope(state):
    if state['source'] == 'bristol' and state.get('scope') == BRISTOL_CATEGORY_SCOPE:
        scope = (BRISTOL_CATEGORY_SCOPE, state.get('bristol_category_id'), state.get('bristol_category_slug'))
        if state.get('bristol_category_parent_id') is not None:
            scope += (state['bristol_category_parent_id'],)
        return scope
    return ()


def bristol_published_menu(state, category, observed_at):
    menu = state.get('bristol_food_menu')
    if not isinstance(menu,dict):
        return None
    categories, count = menu.get('categories'), menu.get('retailer_menu_rows')
    stamp = card_observed_time(menu.get('observed_at'))
    selected = {'id':category['category_id'],'title':category['title'],'slug':category['slug']}
    if 'parent_id' in category:
        selected.update(parent_id=category['parent_id'], parent_title=category['parent_title'])
    if (not isinstance(categories,list) or type(count) is not int
            or not all(isinstance(item,dict) and type(item.get('id')) is int
                       and type(item.get('parent_id',item['id'])) is int for item in categories)
            or len({item.get('parent_id',item['id']) for item in categories})>count
            or selected not in categories or stamp is None or not 0 <= observed_at-stamp <= 300
            or menu.get('fingerprint') != food_menu_fingerprint(categories,count)):
        return None
    return menu


def fixprice_published_category(state):
    """Validate the menu from the chosen branch session and fingerprint its ID/path pairs."""
    category_id, path = state['fp_category_id'], state['fp_category']
    category = {'category_id':category_id, 'path':path, 'pfm':state['fp_pfm']}
    root = state.get('fp_category_kind') == 'food_root'
    menu = state.get('fp_menu')
    if root:
        category.update(kind='food_root', head_verified=state.get('fp_head_verified') is True)
    if menu is None:
        if (root and (state['fp_seen'] or state['next_offset'] != 0)
                or state['pages_read'] and (category_id,path) != FIXPRICE_LEGACY_DAIRY):
            raise ValueError('fixprice_menu_missing')
        return category
    if not isinstance(menu,dict):
        raise ValueError('fixprice_menu_unverified')
    observed_at = menu.get('observed_at')
    observed = card_observed_time(observed_at)
    stamp = state.get('read_at')
    leaves = menu.get('categories')
    if (observed is None or type(stamp) not in {int,float} or not 0 <= stamp-observed <= 300
            or not isinstance(leaves,list)):
        raise ValueError('fixprice_menu_unverified')
    categories, paths = {}, set()
    for leaf in leaves:
        ident, route, title = (leaf.get(key) for key in ('id','path','title')) if isinstance(leaf,dict) else (None,None,None)
        if (type(ident) is not int or ident <= 0 or ident in categories or not isinstance(route,str)
                or not FIXPRICE_FOOD_LEAF_PATH.fullmatch(route) or route in paths
                or not isinstance(title,str) or not title.strip() or re.search(r'[\x00-\x1f\x7f]',title)):
            raise ValueError('fixprice_menu_leaf_unverified')
        categories[ident] = {'id':ident, 'path':route, 'title':title}
        paths.add(route)
    selected = menu.get('root') if root else categories.get(category_id)
    if (not isinstance(selected,dict) or selected.get('path') != path
            or type(selected.get('id')) is not int or selected['id'] != category_id
            or not isinstance(selected.get('title'),str) or not selected['title'].strip()
            or re.search(r'[\x00-\x1f\x7f]',selected['title'])):
        raise ValueError('fixprice_menu_selection_unverified')
    entries = [categories[ident] for ident in sorted(categories)]
    fingerprint = hashlib.sha256(json.dumps([(leaf['id'],leaf['path']) for leaf in entries]).encode()).hexdigest()
    category.update(title=selected['title'], menu={'observed_at':observed_at,
                    'declared_leaf_count':len(entries), 'fingerprint':fingerprint, 'categories':entries})
    return category


def fixprice_progress(state, previous=None):
    """Verify native row keys and immutable store, PFM, page size and category."""
    scope = state.get('scope')
    category, category_id = state.get('fp_category'), state.get('fp_category_id')
    kind = state.get('fp_category_kind')
    root = kind == 'food_root'
    if (state.get('source') != 'fixprice' or cursor_channel(state) != 'direct'
            or scope not in {'search_results', FIXPRICE_CATEGORY_SCOPE}
            or not isinstance(state.get('fp_pfm'), str) or not state['fp_pfm'].strip()
            or type(state.get('fp_page_size')) is not int or not 1 <= state['fp_page_size'] <= 40):
        raise ValueError('fixprice_context_unverified')
    if scope == FIXPRICE_CATEGORY_SCOPE:
        if root:
            if (type(category_id) is not int or (category_id,category) != (FIXPRICE_FOOD_CATEGORY_ID,FIXPRICE_FOOD_ROOT)
                    or 'fp_category_parent_id' not in state or state['fp_category_parent_id'] is not None):
                raise ValueError('fixprice_category_unverified')
        elif (kind is not None or not isinstance(category,str) or not FIXPRICE_FOOD_LEAF_PATH.fullmatch(category)
                or type(category_id) is not int or category_id <= 0 or category_id == FIXPRICE_FOOD_CATEGORY_ID):
            raise ValueError('fixprice_category_unverified')
    elif any(value is not None for value in (category,category_id,kind,state.get('fp_menu'))):
        raise ValueError('fixprice_category_unverified')
    offset, following = state.get('offset'), state.get('next_offset')
    ids, seen, boundary = state.get('product_ids'), state.get('fp_seen'), state.get('fp_boundary')
    total, pages = state.get('total_index_hits'), state.get('pages_read')
    size, next_page = state['fp_page_size'], state.get('fp_next_page')
    if (type(offset) is not int or offset < 0 or type(pages) is not int or pages < 0
            or not all(isinstance(values, list) and all(isinstance(sku, str) and sku for sku in values)
                       and len(set(values)) == len(values) for values in (ids, seen, boundary))
            or len(ids) > pages * size or len(boundary) > size
            or len(seen) != offset + len(ids) or seen[offset:] != ids
            or boundary and seen[-len(boundary):] != boundary
            or seen and not boundary
            or total is not None and (type(total) is not int or total < len(seen))):
        raise ValueError('fixprice_window_unverified')
    if scope == FIXPRICE_CATEGORY_SCOPE:
        if any(not re.fullmatch(r'[0-9]+(?::[0-9]+)?',sku) for sku in seen):
            raise ValueError('fixprice_category_keys_unverified')
        menu = fixprice_published_category(state).get('menu')
        if offset and previous and previous.get('fp_menu') is not None:
            previous_menu = fixprice_published_category(previous)['menu']
            if not menu or menu['fingerprint'] != previous_menu['fingerprint']:
                raise ValueError('fixprice_menu_changed')
    if root:
        head = state.get('fp_head')
        verified = state.get('fp_head_verified')
        if (head != seen[:size] or type(verified) is not bool or verified != (following is None)
                or offset and previous and head != previous.get('fp_head')):
            raise ValueError('fixprice_head_unverified')
    if following is None:
        if total is None or total != len(seen) or next_page is not None:
            raise ValueError('fixprice_tail_unverified')
    elif (type(following) is not int or following != len(seen)
            or type(next_page) is not int or next_page < 1 or following != (next_page-1)*size
            or len(boundary) != min(size,following)):
        raise ValueError('fixprice_window_unverified')
    if previous and (fixprice_cursor_scope(state) != fixprice_cursor_scope(previous)
            or offset != previous.get('next_offset') or seen[:offset] != previous.get('fp_seen')):
        raise ValueError('fixprice_boundary_unverified')
    return state


def exact_branch_price_offers(state, result, skus):
    source = state['source']
    lenta_category = lenta_category_id(state)
    channel = LENTA_PICKUP_CHANNEL if lenta_category is not None else 'direct'
    if (result is None or result.source != source or result.status not in {'ok','partial'}
            or result.cache_hit or result.read_method == 'access_check' or cursor_channel(state) != channel):
        return []
    bristol_category = bristol_cursor_scope(state)
    magnolia_category = magnolia_cursor_scope(state)
    globus_category = globus_cursor_scope(state)
    store = state['store']
    if not normalized_address(store.get('address')) or state.get('winelab_locator_only'):
        return []
    accepted = []
    for offer in (*result.offers, *result.catalog_price_evidence):
        actual = offer.store
        if (offer.source != source or offer.sales_channel != channel or price_sku(offer) not in skus
                or not actual or actual.id != store['id'] or not offer.store_context_verified
                or normalized_address(actual.address) != normalized_address(store.get('address'))
                or offer.fulfillment != 'pickup' or offer.cache_hit or offer.price_is_reference_only
                or offer.price_audience == 'personal' or not math.isfinite(offer.price_rub) or offer.price_rub <= 0):
            continue
        if lenta_category is not None:
            expected_url = LENTA_BASE + '/catalog/v1/items?' + urlencode(lenta_catalog_params(
                actual,offset=state['offset'],limit=state['limit'],category=lenta_category))
            if (result.read_method != 'api' or offer.price_context_method != LENTA_CATEGORY_PRICE_CONTEXT
                    or offer.id != offer.catalog_product_id or expected_url not in offer.evidence_urls):
                continue
        if source == 'amwine':
            candidates = state.get('am_candidates')
            matches = [row for row in candidates if isinstance(row,dict) and row.get('article') == price_sku(offer)] \
                      if isinstance(candidates,list) else []
            if (len(matches) != 1 or str(matches[0].get('id')) != offer.catalog_product_id
                    or offer.id != store['id'] + ':' + offer.catalog_product_id
                    or not isinstance(matches[0].get('path'),str)
                    or offer.url != 'https://amwine.ru' + matches[0]['path']):
                continue
        if source == 'fixprice':
            parts = offer.id.split(':')
            observed = card_observed_time(offer.observed_at)
            stamp = state.get('read_at')
            if (result.read_method != 'api' or offer.price_context_method != 'store_card_and_native_store_headers'
                    or not offer.catalog_product_id or len(parts) not in (1, 2)
                    or parts[0] != offer.catalog_product_id or not all(parts)
                    or offer.package_revision != ('fixprice-variant:' + parts[-1] if len(parts)==2 else None)
                    or observed is None or type(stamp) not in {int,float} or not math.isfinite(stamp)
                    or not stamp - 300 <= observed <= stamp + 5):
                continue
            if state.get('scope') == FIXPRICE_CATEGORY_SCOPE:
                read = offer.metrics.get('catalog_read')
                if (not isinstance(read,dict) or read.get('scope') != 'published_category'
                        or read.get('category_path') != state['fp_category']
                        or type(read.get('category_id')) is not int
                        or read.get('category_id') != state['fp_category_id']):
                    continue
        if bristol_category:
            read = offer.metrics.get('catalog_read')
            if (not isinstance(read,dict) or read.get('scope') != 'published_category'
                    or type(read.get('category_id')) is not int or read['category_id'] != bristol_category[1]
                    or read.get('parent_category_id') != state.get('bristol_category_parent_id')):
                continue
        if magnolia_category:
            read = offer.metrics.get('catalog_read') or {}
            if (result.read_method != 'api' or offer.price_context_method != 'magnolia_published_category_pickup'
                    or offer.id != store['id'] + ':' + offer.catalog_product_id
                    or read.get('scope') != 'published_category' or read.get('category_path') != magnolia_category[1]
                    or state['page_url'] not in offer.evidence_urls):
                continue
        if globus_category:
            from .providers import Globus
            from .globus_catalog import CATEGORY_ROUTE
            read = offer.metrics.get('catalog_read') or {}
            observed = card_observed_time(offer.observed_at)
            if (result.read_method != 'api' or offer.price_context_method != 'globus_guest_store_readback'
                    or offer.id != offer.catalog_product_id or offer.requires_loyalty
                    or read.get('scope') != 'published_category' or read.get('category_id') != globus_category[1]
                    or read.get('category_path') != globus_category[2]
                    or Globus.base + CATEGORY_ROUTE not in offer.evidence_urls
                    or observed is None or not 0 <= state['read_at']-observed <= 300):
                continue
            category = state['globus_category']
            if (category.get('scope') == 'promotion_group'
                    and (read.get('selection_scope') != 'promotion_group'
                         or read.get('category_ids') != category['category_ids'])):
                continue
        coords = [actual.latitude,actual.longitude,store.get('latitude'),store.get('longitude')]
        if (not all(type(value) in {int,float} and math.isfinite(value) for value in coords)
                or distance(*coords) > 30):
            continue
        accepted.append(offer)
    return accepted


def exact_branch_price_evidence(offers):
    fields = {'id','catalog_product_id','source','name','amount','amount_unit','url','sales_channel','observed_at',
              'price_rub','regular_price_rub','price_basis','unit_price','unit_price_unit','price_valid_until',
              'price_context_method','price_is_reference_only','requires_loyalty','price_audience','price_condition',
              'quantity_promotion','store','store_context_verified','fulfillment','evidence_urls','package_revision'}
    evidence = {}
    for offer in offers:
        sku = price_sku(offer)
        if sku is None:
            continue
        if offer.observed_at >= (evidence.get(sku) or {}).get('observed_at',''):
            evidence[sku] = offer.model_dump(include=fields, mode='json', exclude_none=True)
            if offer.source == 'fixprice':
                evidence[sku]['nutrition'] = offer.nutrition.model_dump(mode='json')
                read = offer.metrics.get('catalog_read')
                if (isinstance(read,dict) and read.get('nutrition_scope') in {'product','variant'}
                        and card_observed_time(read.get('nutrition_observed_at')) is not None
                        and offer.nutrition.basis in {'100g','100ml'}
                        and any(getattr(offer.nutrition,field) is not None
                                for field in ('kcal','protein','fat','carbs','fiber'))):
                    evidence[sku].update(nutrition_observed_at=read['nutrition_observed_at'],
                                         nutrition_scope=read['nutrition_scope'])
            if offer.source == 'amwine':
                evidence[sku]['retailer_article'] = sku
                read = offer.metrics.get('catalog_read') or {}
                for key in ('category_path','match_query'):
                    if isinstance(read.get(key),str):
                        evidence[sku][key] = read[key]
    return evidence


def x5_window_prices(state, result, detail_rows):
    """Only current exact package prices from this accepted SAP window enter its pass."""
    from .market import variant_name_tokens
    from .product_links import pyaterochka_product_url

    anchors = {sku:(anchor,detail) for sku,_,_,anchor,_,detail in detail_rows}
    accepted = exact_branch_price_offers(state,result,set(anchors))
    verified = []
    for offer in accepted:
        sku = offer.catalog_product_id
        anchor,detail = anchors[sku]
        if (offer.id != sku or offer.url != pyaterochka_product_url(sku) or offer.price_basis != 'package'
                or (offer.amount,offer.amount_unit) != (anchor['amount'],anchor['amount_unit'])
                or variant_name_tokens(offer.name,(offer.amount,offer.amount_unit))
                   != variant_name_tokens(anchor['name'],(anchor['amount'],anchor['amount_unit']))
                or detail and detail['state'] == 'context_unverified'):
            continue
        search_url = anchor['listing_url'] + '?' + urlencode({'q':state['query'],'mode':'store'})
        if offer.price_context_method == 'x5_selected_store_search':
            if offer.observed_at != anchor['listed_at'] or search_url not in offer.evidence_urls:
                continue
        elif offer.price_context_method == 'x5_selected_store_product_detail':
            if (not detail or detail['state'] != 'verified' or offer.observed_at != detail['observed_at']
                    or detail['source_url'] not in offer.evidence_urls):
                continue
        else:
            continue
        verified.append(offer)
    return exact_branch_price_evidence(verified)


def x5_window_stock(state, detail_rows, observed_at):
    """Keep addressed listing or exact product stock without requiring a price."""
    from .x5 import x5_detail_identity

    observations = state.get('x5_stock_observations')
    if not isinstance(observations,dict):
        return {}
    cards = {}
    for sku,_,listed,anchor,_,detail in detail_rows:
        events = observations.get(sku)
        if not isinstance(events,dict) or detail and detail['state']=='context_unverified':
            continue
        identity = list(x5_detail_identity(anchor))
        for scope in ('search','detail'):
            event = events.get(scope)
            if not isinstance(event,dict) or event.get('identity') != identity:
                continue
            stamp = card_observed_time(event.get('observed_at'))
            if stamp is None or stamp < listed or not 0 <= observed_at-stamp <= 300:
                continue
            if scope == 'search':
                if event['observed_at'] != anchor['listed_at'] or event.get('source_url') != anchor['listing_url']:
                    continue
            elif (not detail or detail['state'] != 'verified' or event['observed_at'] != detail['observed_at']
                  or event.get('source_url') != detail['source_url']):
                continue
            if not {'catalog_quantity','reported_available'}.intersection(event):
                continue
            quantity, available = event.get('catalog_quantity'), event.get('reported_available')
            valid_quantity = type(quantity) in (int,float) and 0 <= quantity < math.inf
            if ('catalog_quantity' in event and not valid_quantity
                    or 'reported_available' in event and type(available) is not bool):
                continue
            cards[sku] = {key:event[key] for key in ('identity','observed_at','source_url','catalog_quantity','reported_available')
                          if key in event} | {
                'stock_evidence':f'x5_store_{scope}',
                'published_availability':'out_of_stock' if quantity == 0 or available is False else 'in_stock',
            }
    return cards


def amwine_manifest_articles(rows):
    from .amwine import card_path

    if not isinstance(rows,list):
        raise ValueError('am_listing_context_unverified')
    articles, native_ids, unknown_paths = [], set(), set()
    paths = Counter()
    for row in rows:
        if not isinstance(row,dict) or not {'id','article','path'} <= row.keys():
            raise ValueError('am_listing_context_unverified')
        native_id, article, path = row['id'],row['article'],row['path']
        if (not isinstance(native_id,str) or not native_id or native_id.strip()!=native_id
                or native_id in native_ids or not isinstance(path,str) or card_path(path)!=path
                or article is not None and (not isinstance(article,str) or not article
                                            or article=='None' or article.strip()!=article)):
            raise ValueError('am_listing_context_unverified')
        native_ids.add(native_id)
        paths[path] += 1
        if article is None:
            unknown_paths.add(path)
        else:
            articles.append(article)
    if len(set(articles)) != len(articles) or any(paths[path] != 1 for path in unknown_paths):
        raise ValueError('am_listing_context_unverified')
    return articles


def amwine_slots(rows, articles, total):
    return {'rows_read':rows,'rows_without_article':rows-articles,'reported_rows':total}


def am_listing_progress(state, previous=None):
    """Validate the fresh category suffix, independently from the card cursor."""
    batch = state.get('am_listing_batch')
    if batch is None:
        return None
    previous = previous or {}
    rows, old = state.get('am_listing_rows'), previous.get('am_listing_rows', [])
    if (not state.get('am_category') or not isinstance(batch,dict)
            or not {'offset','next_offset','total','complete','ids','pages_read','observed_at'} <= batch.keys()
            or not isinstance(rows,list)
            or not isinstance(old,list) or rows[:len(old)] != old):
        raise ValueError('am_listing_context_unverified')
    ids, total = batch.get('ids'), batch.get('total')
    articles = amwine_manifest_articles(rows)
    slots = amwine_slots(len(rows), len(articles), total)
    declared_slots = batch.get('amwine_listing_slots',slots)
    if (type(batch.get('offset')) is not int or batch['offset'] != len(old)
            or not isinstance(ids,list) or ids != [row['article'] for row in rows[len(old):] if row['article'] is not None]
            or type(total) is not int or total < len(rows) or state.get('am_listing_total') != total
            or old and previous.get('am_listing_total') != total
            or declared_slots!=slots or any(type(value) is not int for value in declared_slots.values())
            or type(batch.get('complete')) is not bool
            or type(batch.get('pages_read')) is not int or batch['pages_read'] < 1
            or type(batch.get('observed_at')) not in {int,float} or not math.isfinite(batch['observed_at'])):
        raise ValueError('am_listing_window_unverified')
    if batch['complete']:
        if batch.get('next_offset') is not None or len(rows) != total:
            raise ValueError('am_listing_tail_unverified')
    elif type(batch.get('next_offset')) is not int or batch['next_offset'] != len(rows) or len(rows)==len(old):
        raise ValueError('am_listing_window_unverified')
    return {key:batch[key] for key in ('offset','next_offset','total','complete','ids','pages_read','observed_at')} | {
        'amwine_listing_slots':slots,
    }


def amwine_card_progress(state, previous, position, following, pages_read, processed, cards, *, listing_validated):
    """Reconcile attempted manifest positions with branch-confirmed article identities."""
    listed, candidates = state.get('am_listing_rows'),state.get('am_candidates')
    total = state.get('am_listing_total')
    if (type(total) is not int or not isinstance(listed,list) or not isinstance(candidates,list)
            or total != len(listed) or total != len(candidates) or state.get('am_listing_next_page') is not None
            or state.get('total_index_hits') != total or type(position) is not int or position < 0
            or type(pages_read) is not int or pages_read < 0):
        raise ValueError('am_listing_tail_unverified')
    end = position+pages_read
    before = (previous or {}).get('am_candidates')
    if (end > total or (following is None and end != total)
            or (following is not None and (type(following) is not int or following != end))
            or position and (not previous or previous.get('next_offset') != position
                             or previous.get('am_listing_rows') != listed or not isinstance(before,list)
                             or candidates[:position] != before[:position])):
        raise ValueError('am_card_window_unverified')

    # Validate raw paths separately. A newly resolved row cannot mask an
    # ambiguous path or native ID from the publisher's original list.
    if not listing_validated:
        amwine_manifest_articles(listed)
    amwine_manifest_articles(candidates)
    failures = state.get('am_article_resolution_failures',{})
    if not isinstance(failures,dict):
        raise ValueError('am_card_article_unverified')
    resolved, unknown = [], set()
    for index,(raw,card) in enumerate(zip(listed,candidates)):
        article = card['article']
        if (raw['id'] != card['id'] or raw['path'] != card['path']
                or raw['article'] is not None and raw['article'] != article
                or index >= end and raw['article'] != article):
            raise ValueError('am_card_article_unverified')
        if index < end and article is None:
            unknown.add(raw['id'])
        if position <= index < end and article is not None:
            if raw['article'] is None and article not in (cards or {}):
                raise ValueError('am_card_article_unverified')
            resolved.append(article)
    if (resolved != processed or set(failures) != unknown
            or any(not isinstance(reason,str) or not reason.strip() for reason in failures.values())
            or position and any(failures.get(key) != value
                                for key,value in previous.get('am_article_resolution_failures',{}).items())):
        raise ValueError('am_card_article_unverified')
    slots = amwine_slots(end, end-len(unknown), total)
    declared_slots = state.get('am_card_slots',slots)
    if declared_slots!=slots or any(type(value) is not int for value in declared_slots.values()):
        raise ValueError('am_card_window_unverified')
    return slots


def am_card_observations(state, result, skus, stamp):
    """Keep exact seller statements even when the card withholds a numeric price."""
    from .product_media import image_url, verified_photo

    if (state.get('source')!='amwine' or cursor_channel(state)!='direct'
            or state.get('scope') not in {'suggestions_then_branch_cards','category_then_branch_cards'}
            or result is None or result.source!='amwine' or result.status not in {'ok','partial'}
            or result.cache_hit or result.read_method!='api'):
        return {}
    store = state.get('store') or {}
    candidates = state.get('am_candidates')
    records = result.browser_evidence.get('card_observations')
    if (not normalized_address(store.get('address')) or not isinstance(candidates,list)
            or not isinstance(records,list) or not isinstance(state.get('am_internal_id'),str)):
        return {}
    candidates_by_article = {}
    for candidate in candidates:
        article = candidate.get('article') if isinstance(candidate,dict) else None
        if isinstance(article,str) and article in skus:
            candidates_by_article[article] = None if article in candidates_by_article else candidate
    accepted, conflicts = {}, set()
    for record in records:
        if not isinstance(record,dict):
            continue
        sku = record.get('retailer_article')
        if not isinstance(sku,str) or not sku or sku not in skus or sku in conflicts:
            continue
        candidate = candidates_by_article.get(sku)
        if candidate is None:
            continue
        path = candidate.get('path')
        observed = card_observed_time(record.get('observed_at'))
        if (type(record.get('native_product_id')) not in {str,int}
                or str(record['native_product_id']) != str(candidate.get('id'))
                or record.get('store_id')!=store.get('id')
                or record.get('am_internal_id')!=state['am_internal_id']
                or not isinstance(path,str) or not path.startswith('/catalog/') or '?' in path or '#' in path
                or record.get('url')!='https://amwine.ru'+path
                or record.get('published_availability') not in ('in_stock','out_of_stock','limited','unknown')
                or record.get('physical_stock_verified') is not False
                or observed is None or not 0 <= stamp-observed <= 300):
            continue
        card = {key:record[key] for key in ('retailer_article','native_product_id','store_id','am_internal_id','url',
                'observed_at','published_availability','physical_stock_verified')}
        card.update(nutrition_basis='unknown',nutrition_status='not_read')
        if isinstance(record.get('name'),str) and (name := clean(record['name'])):
            card['name'] = name
            if record.get('nutrition_observed_at') == card['observed_at'] and not assorted_product(name):
                card.update(amwine_nutrition_record(record.get('nutrition'),card['url'],card['observed_at']))
        if url := image_url('amwine',record.get('photo_candidate')):
            card['photo_candidate'] = url
            photo = verified_photo('amwine',record.get('photo'))
            if photo and photo['url'] == url:
                checked = card_observed_time(photo['checked_at'])
                if checked is not None and observed <= checked <= stamp:
                    card['photo'] = photo
        if sku in accepted and accepted[sku]!=card:
            accepted.pop(sku)
            conflicts.add(sku)
        else:
            accepted[sku] = card
    return accepted


def fixprice_category_stock(state, result, skus, stamp):
    """Keep the seller's listing quantities separate from prices and shelf stock."""
    if (result is None or result.source!='fixprice' or result.status not in {'ok','partial'}
            or result.cache_hit or result.read_method!='api'):
        return {}
    records = result.browser_evidence.get('category_stock_observations')
    if not isinstance(records,list):
        return {}
    store_id = state['store']['id']
    accepted, conflicts = {}, set()
    fields = ('retailer_article','category_id','store_id','published_availability','catalog_quantity',
              'observed_at','nutrition_status','physical_stock_verified')
    for record in records:
        if not isinstance(record,dict):
            continue
        sku = record.get('retailer_article')
        quantity = record.get('catalog_quantity')
        variants = record.get('declared_variant_count')
        age_marker = record.get('publisher_age_marker')
        native_category = record.get('native_category_id')
        observed = card_observed_time(record.get('observed_at'))
        if (not isinstance(sku,str) or sku not in skus or sku in conflicts
                or type(record.get('category_id')) is not int or record['category_id']!=state['fp_category_id']
                or record.get('store_id')!=store_id or record.get('fp_pfm')!=state['fp_pfm']
                or 'catalog_quantity' not in record or quantity is not None and (':' not in sku or type(quantity) is not int or quantity<0)
                or variants is not None and (type(variants) is not int or variants<0)
                or age_marker is not None and type(age_marker) is not bool
                or type(native_category) is not int or native_category<=0
                or record.get('nutrition_status')!='not_read' or record.get('physical_stock_verified') is not False
                or observed is None or not 0 <= stamp-observed <= 300):
            continue
        availability = 'in_stock' if quantity else 'unknown'
        if record.get('published_availability')!=availability:
            continue
        stock = {key:record[key] for key in fields}
        stock['native_category_id'] = native_category
        if age_marker is not None:
            stock['publisher_age_marker'] = age_marker
        if variants is not None:
            stock['declared_variant_count'] = variants
        if sku in accepted and accepted[sku]!=stock:
            accepted.pop(sku)
            conflicts.add(sku)
        else:
            accepted[sku] = stock
    return accepted


def winelab_stock_observations(state, result, skus, stamp):
    """Keep published quantities from a verified branch page, independently of BASE prices."""
    if (state.get('source')!='winelab' or state.get('scope')!='search_results'
            or cursor_channel(state)!='direct' or state.get('winelab_locator_only') is not False
            or result is None or result.source!='winelab' or result.status not in {'ok','partial'}
            or result.cache_hit or result.read_method!='api'
            or type(stamp) not in {int,float} or not math.isfinite(stamp)):
        return None
    store = state['store']
    store_id, address = store['id'], normalized_address(store.get('address'))
    records = result.browser_evidence.get('stock_observations')
    branches = result.browser_evidence.get('branches')
    checkpoints = result.browser_evidence.get('pagination')
    if not address or not all(isinstance(value,list) for value in (records,branches,checkpoints)):
        return None
    branch = [row for row in branches if isinstance(row,dict) and row.get('store_id')==store_id]
    saved = [row for row in checkpoints if isinstance(row,dict) and isinstance(row.get('store'),dict)
             and row['store'].get('id')==store_id]
    if (len(branch)!=1 or branch[0].get('pos_readback_verified') is not True
            or normalized_address(branch[0].get('address'))!=address or len(saved)!=1):
        return None
    checkpoint = saved[0]
    checkpoint_fields = ('source','scope','query','read_at','offset','next_offset','product_ids','pages_read')
    if (any(checkpoint.get(key)!=state.get(key) for key in checkpoint_fields)
            or cursor_channel(checkpoint)!='direct' or checkpoint.get('winelab_locator_only') is not False
            or normalized_address(checkpoint['store'].get('address'))!=address
            or any(checkpoint['store'].get(key)!=store.get(key) for key in ('latitude','longitude'))):
        return None

    accepted, conflicts = {}, set()
    fields = {'retailer_article','store_id','store_address','observed_at','catalog_quantity','preorder',
              'order_blocked','published_availability','nutrition_status','physical_stock_verified'}
    for record in records:
        if not isinstance(record,dict) or not fields.issubset(record):
            continue
        sku, quantity = record['retailer_article'], record['catalog_quantity']
        preorder, blocked = record['preorder'], record['order_blocked']
        observed = card_observed_time(record['observed_at'])
        if (not isinstance(sku,str) or not sku or sku not in skus or sku in conflicts
                or record['store_id']!=store_id or not isinstance(record['store_address'],str)
                or normalized_address(record['store_address'])!=address
                or (quantity is not None and (type(quantity) is not int or quantity<0))
                or (preorder is not None and type(preorder) is not bool) or type(blocked) is not bool
                or record['nutrition_status']!='not_read' or record['physical_stock_verified'] is not False
                or observed is None or not 0 <= stamp-observed <= 300
                or record['published_availability']!=published_stock_state(quantity,preorder,blocked)):
            continue
        stock = {key:record[key] for key in fields}
        stock['store_address'] = store['address']
        if isinstance(name := record.get('name'),str) and name and clean(name)==name:
            stock['name'] = name
            stock['exact_variant'] = record.get('exact_variant') is True and winelab_exact_title(name)
            if stock['exact_variant'] and winelab_image_sku(url := record.get('photo_candidate'))==sku:
                stock['photo_candidate'] = url
                if (photo := verified_photo('winelab',record.get('photo'))) and photo['url']==url:
                    checked = card_observed_time(photo['checked_at'])
                    if checked is not None and observed <= checked <= stamp:
                        stock['photo'] = photo
        if sku in accepted and accepted[sku]!=stock:
            accepted.pop(sku)
            conflicts.add(sku)
        else:
            accepted[sku] = stock
    return accepted


def is_dixy_budget_checkpoint(state, error):
    if (error != 'request_budget' or state.get('stop_reason') != error or state['source'] != 'dixy'
            or cursor_channel(state) not in DIXY_STORE_CHANNELS
            or state.get('scope') != 'network_index_then_store_article_prices'):
        return False
    position, following, total = cursor_position(state), cursor_position(state,following=True), state.get('total_index_hits')
    ids = processed_ids(state)
    return (all(type(value) is int for value in (position, following, total))
            and 0 <= position < following < total
            and following-position == len(ids)
            and all(isinstance(sku,str) and sku for sku in ids)
            and len(set(ids)) == len(ids))


def unresolved_days(row):
    if 'unresolved_days' in row:
        return dict(row['unresolved_days'])
    # Older cursors kept unresolved articles only for their last recorded day.
    return dict.fromkeys(row.get('unresolved_ids', []), row.get('read_day'))


def unresolved_reasons(row, days):
    saved = row.get('unresolved_reasons')
    if saved is not None:
        return {sku: reason for sku, reason in saved.items() if sku in days}
    # Migrate only causes we can still link to the cursor's last page.
    return {sku: reason for sku, reason in (row.get('state') or {}).get('unresolved_reasons', {}).items()
            if sku in days and days[sku] == row['read_day']}


def can_retry_prices(row):
    if row['source']!='dixy' or not row.get('unresolved_ids'):
        return False
    if completed_dixy_price_cursor(row):
        return True
    state = row['state']
    following = state.get('next_offset')
    return (row['status']=='pending' and cursor_channel(state) in DIXY_STORE_CHANNELS
            and state.get('scope')=='network_index_then_store_article_prices'
            and type(following) is int and following>0 and bool(row.get('dixy_retry_anchors'))
            and row.get('read_day')==observation_day(time.time()))


def completed_dixy_price_cursor(row):
    return (row['source']=='dixy' and row['status']=='complete'
            and cursor_channel(row['state']) in DIXY_STORE_CHANNELS)


DIXY_PRICE_ACCESS_STOPS = {'access_check','captcha','http_forbidden','needs_login','rate_limited'}


def price_retry_backoff(retry):
    # A missing or malformed index can be retried on demand. Apply a delay
    # when the source rejects access or a whole sweep has just finished.
    reason = retry.get('stop_reason')
    return retry.get('retry_after',0) if reason is None or reason in DIXY_PRICE_ACCESS_STOPS else 0


def dixy_publisher_retry_after(retry):
    observed = (retry.get('read_failure') or {}).get('retry_after')
    return observed if type(observed) in (int,float) and math.isfinite(observed) and observed > 0 else 0


def dixy_retry_depth(row, result, confirmed, retry, attempted, started, checked_at):
    from .dixy_field_store import product_key
    from .market import canonical_text

    state = row['state']
    channel = cursor_channel(state)
    if result is None or channel not in DIXY_STORE_CHANNELS or result.source!='dixy' or result.cache_hit:
        return None
    prices = dixy_price_evidence(state,result,confirmed)
    cards = {}
    if started is not None and (raw := retry.get('dixy_card_observations')):
        retry_state = {**state,'dixy_card_observations':raw}
        verified = dixy_address_card_evidence(retry_state,result,attempted,checked_at) or {}
        anchors = row.get('dixy_retry_anchors',{})
        for sku, card in verified.items():
            observed = card_observed_time(card['observed_at'])
            variant = product_key(sku,card.get('product_id'),card.get('exact_name'),card.get('url'))
            anchor = anchors.get(sku)
            if (variant and observed >= started
                    and (not anchor or (canonical_text(anchor['name']) == variant[2]
                                        and anchor.get('product_id',variant[1]) == variant[1]))):
                cards[sku] = card
    if not prices and not cards:
        return None
    depth = dict(price_evidence_only=True,source='dixy',store=state['store'],channel=channel,query=state['query'],
                 pass_observed_at=state.get('read_at',row['last_attempt']),sku_prices=prices)
    if cards:
        reasons = retry.get('unresolved_reasons',{})
        price_gaps = {'price_hidden','numeric_price_missing','weighted_price_unverified','card_unverified'}
        depth.update(sku_card_observations=cards,
                     sku_card_index_names={sku:anchors[sku]['name'] for sku in cards if sku in anchors},
                     sku_card_price_gaps={sku:reasons[sku] for sku in cards if reasons.get(sku) in price_gaps})
    return depth


def dixy_retry_anchors(evidence, unresolved, previous, checked_at, *, update_existing=True):
    from .dixy import dixy_article_anchor

    saved = {sku:anchor for sku,anchor in previous.items() if sku in unresolved}
    stamp = card_observed_time(evidence.get('index_observed_at'))
    if stamp is None or not 0 <= checked_at - stamp <= 300:
        return saved
    for sku, raw in (evidence.get('dixy_article_anchors') or {}).items():
        if (sku in unresolved and (update_existing or sku not in saved)
                and (anchor := dixy_article_anchor(raw)) and anchor['id'] == sku
                and stamp >= (card_observed_time((saved.get(sku) or {}).get('index_observed_at')) or 0)):
            if (saved.get(sku) or {}).get('product_id'):
                # Until the old quote is checked, a later index discovery cannot replace its exact variant.
                continue
            saved[sku] = {**anchor, 'index_observed_at': evidence['index_observed_at']}
    return saved


def saved_dixy_retry_selection(row, candidates, clock):
    from .dixy import dixy_article_anchor

    anchors = {}
    checked = row.get('dixy_saved_retry_times',{})
    next_attempt = {}
    incomplete = row['status']!='complete'
    day = observation_day(clock) if incomplete else None
    if incomplete and row.get('read_day') != day:
        return {},[],0
    recheck = set(row.get('dixy_retry_recheck',()))
    for sku, raw in row.get('dixy_retry_anchors',{}).items():
        if (sku in candidates and sku not in recheck
                and (anchor := dixy_article_anchor(raw)) and anchor['id'] == sku
                and (indexed := card_observed_time(raw.get('index_observed_at'))) is not None
                and (not incomplete or indexed<=clock and observation_day(indexed)==day)):
            anchors[sku] = anchor
            wait = checked.get(sku,0) + DIXY_EMPTY_SWEEP_FIRST_DELAY
            next_attempt[sku] = max(wait,indexed+CURSOR_FAILURE_COOLDOWN) if incomplete else wait
    reasons = row.get('unresolved_reasons') or {}
    due = sorted((sku for sku,stamp in next_attempt.items() if stamp <= clock),
                 key=lambda sku:(reasons.get(sku)!='price_expired',next_attempt[sku],sku))
    return anchors, due, min(next_attempt.values(),default=0)


def catalog_cooldown(row, state):
    source = row['source']
    store = (row.get('state') or {}).get('store') or {}
    branch = f"{source}:{store.get('id')}"
    return max(state.get('source_paused_until', {}).get(source, 0),
               state.get('branch_paused_until', {}).get(branch, 0),
               state.get('cursor_paused_until', {}).get(row['id'], 0))


def perekrestok_cursor_eligible(state):
    return state.get('perekrestok_in_latest_menu') is not False and not state.get('perekrestok_anchor_superseded')


def perekrestok_refresh_due(row):
    state = row['state']
    read_at = state.get('read_at')
    if (row['source'] == PEREKRESTOK and row['status'] == 'complete'
            and type(read_at) in (int,float) and math.isfinite(read_at) and read_at > 0
            and state.get('next_offset') is None and perekrestok_cursor_eligible(state)
            and perekrestok_cursor_scope(state)
            and perekrestok_refresh_anchor(state['perekrestok_category'])):
        return read_at + 24 * 3600
    return None


def lenta_refresh_due(row):
    from .lenta_catalog import SECTION_MAX_AGE

    state = row['state']
    stamp = state.get('read_at')
    if (lenta_category_id(state) is not None and row['status']=='complete'
            and state.get('lenta_head_verified') is True
            and state.get('next_offset') is None and type(stamp) in (float,int) and math.isfinite(stamp) and stamp>0):
        return stamp + SECTION_MAX_AGE
    return None


def magnolia_refresh_due(row):
    state = row['state']
    read_at = state.get('read_at')
    if (row['source']=='magnolia' and row['status']=='complete'
            and cursor_channel(state)=='direct' and state.get('next_page') is None
            and (state.get('total_index_hits') is not None or state.get('magnolia_refresh'))
            and magnolia_cursor_scope(state)
            and type(read_at) in (float,int) and math.isfinite(read_at) and read_at>0):
        return read_at + 24 * 3600
    return None


def magnolia_refresh_work(row):
    return (magnolia_refresh_due(row) is not None
            or row['source']=='magnolia' and row['status']!='complete' and bool(row['state'].get('magnolia_refresh')))


def scheduled_at(row, state, *, retry_prices=False):
    source = row['source']
    if not source_policy(source)['scheduled_discovery'] or not cursor_in_sales_scope(row):
        return None
    cursor = row.get('state') or {}
    if not perekrestok_cursor_eligible(cursor):
        return None
    if source == 'globus' and cursor.get('globus_in_menu') is False:
        return None
    if source=='lenta' and lenta_category_id(cursor) is not None and row.get('last_error') in UNREADABLE_CATEGORY_STOPS:
        return None
    if source=='krasnoe_beloe' and cursor.get('kb_manifest_day')!=observation_day(time.time()):
        return None
    if source=='krasnoe_beloe' and cursor.get('scope')==KB_CATEGORY_SCOPE and not usable_category_manifest(cursor.get('kb_city_category')):
        return None
    pause = catalog_cooldown(row,state)
    if retry_prices:
        if not can_retry_prices(row):
            return None
        retry = row.get('price_retry') or {}
        checked = retry.get('checked_at', 0)
        next_exact = 0
        if row.get('dixy_retry_anchors'):
            candidates = set(row['unresolved_ids'])
            anchors, _, next_attempt = saved_dixy_retry_selection(row,candidates,time.time())
            if row['status']!='complete' and not anchors:
                return None
            if row['status']!='complete' or candidates <= anchors.keys():
                next_exact = next_attempt
        return max(pause, price_retry_backoff(retry), checked+CURSOR_FAILURE_COOLDOWN if checked else 0, next_exact)
    if row['status'] != 'complete':
        return max(pause, row.get('retry_after', 0))
    if (refresh := perekrestok_refresh_due(row)) is not None:
        return max(pause, refresh)
    if (refresh := magnolia_refresh_due(row) or lenta_refresh_due(row)) is not None:
        return max(pause, row.get('retry_after',0), refresh)
    return None


def queue_status(rows, state, clock):
    page_times = [due for row in rows if (due := scheduled_at(row, state)) is not None]
    price_times = [due for row in rows if (due := scheduled_at(row, state, retry_prices=True)) is not None]
    return {'ready':sum(due <= clock for due in page_times),
            'ready_price_retries':sum(due <= clock for due in price_times),
            'next_attempt_after':min((due for due in page_times+price_times if due > clock),default=None),
            'pending':sum(row['status']=='pending' and (row.get('state') or {}).get('globus_in_menu') is not False
                          and perekrestok_cursor_eligible(row.get('state') or {})
                          for row in rows),
            'paused':sum(row['status']=='paused' and (row.get('state') or {}).get('globus_in_menu') is not False
                         and perekrestok_cursor_eligible(row.get('state') or {})
                         for row in rows)}


def queue_by_source(rows):
    groups = {}
    for row in rows:
        groups.setdefault(row['source'], []).append(row)
    return [{
        'source': source,
        'unique_catalog_ids_observed': len({sku for row in group for sku in row['seen_ids']}),
        'pages_read': sum(row['pages_read'] for row in group),
        'unfinished_queries': sum(row['status'] != 'complete' and (row.get('state') or {}).get('globus_in_menu') is not False
                                  and perekrestok_cursor_eligible(row.get('state') or {})
                                  for row in group),
        'paused_queries': sum(row['status']=='paused' and perekrestok_cursor_eligible(row.get('state') or {})
                              for row in group),
        'completed_queries_with_unresolved': sum(
            row['status'] == 'complete' and bool(row['unresolved_ids']) for row in group),
        'unresolved_products': sum(len(row['unresolved_ids']) for row in group),
        'unresolved_products_from_prior_days': sum(
            row['unresolved_products_from_prior_days'] for row in group),
        'full_assortment_verified': False,
    } for source, group in sorted(groups.items())]


class CatalogQueue:
    def __init__(self,runtime):
        self.path=runtime/'catalog-queue.sqlite3'
        self._dixy_categories_recovered = False
        self._dixy_legacy_prices_recovered = False
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('CREATE TABLE IF NOT EXISTS cursors(id TEXT PRIMARY KEY,data TEXT,updated REAL)')
            db.execute('''CREATE TABLE IF NOT EXISTS catalog_batches(
                id TEXT PRIMARY KEY, job_id TEXT, created REAL NOT NULL, depth TEXT,
                offers TEXT NOT NULL, depth_done INTEGER NOT NULL, events_done INTEGER NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS batches_job ON catalog_batches(job_id)')
            db.execute('''CREATE TABLE IF NOT EXISTS catalog_observations(
                batch_id TEXT PRIMARY KEY, payload TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS catalog_source_pauses(
                source TEXT PRIMARY KEY, retry_after REAL NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS perekrestok_branch_pauses(
                store_id TEXT PRIMARY KEY, retry_after REAL NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS perekrestok_menus(
                store_id TEXT PRIMARY KEY, data TEXT NOT NULL, observed REAL NOT NULL,
                job_id TEXT, new_candidates INTEGER NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS magnolia_menus(
                store_id TEXT PRIMARY KEY, data TEXT NOT NULL, observed REAL NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS lenta_menus(
                store_id TEXT PRIMARY KEY, data TEXT NOT NULL, observed REAL NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS x5_detail_records(
                cursor_id TEXT NOT NULL, generation TEXT NOT NULL, sku TEXT NOT NULL,
                identity TEXT NOT NULL, listed_at REAL NOT NULL, anchor TEXT NOT NULL,
                detail_observed_at REAL, detail TEXT, last_attempt_at REAL, last_attempt_state TEXT,
                PRIMARY KEY(cursor_id,generation,sku,identity))''')
            additions = {'last_attempt_at':'REAL','last_attempt_state':'TEXT'}
            x5_columns = {column[1] for column in db.execute('PRAGMA table_info(x5_detail_records)')}
            if additions.keys() - x5_columns:
                # The foreground server and background scheduler may open the old schema together.
                db.execute('BEGIN IMMEDIATE')
                x5_columns = {column[1] for column in db.execute('PRAGMA table_info(x5_detail_records)')}
                for name,kind in additions.items():
                    if name not in x5_columns:
                        db.execute(f'ALTER TABLE x5_detail_records ADD COLUMN {name} {kind}')
            db.execute('''CREATE TABLE IF NOT EXISTS globus_menus(
                store_id TEXT PRIMARY KEY, data TEXT NOT NULL, observed REAL NOT NULL)''')
        self.path.chmod(0o600)

    @staticmethod
    def _pause_source(db, source, retry_after):
        db.execute('''INSERT INTO catalog_source_pauses VALUES(?, ?)
                      ON CONFLICT(source) DO UPDATE SET retry_after=max(retry_after, excluded.retry_after)''',
                   (source, retry_after))

    def pause_source(self, source, retry_after):
        with closing(sqlite3.connect(self.path)) as db, db:
            self._pause_source(db, source, retry_after)

    def source_retry_after(self, source):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT retry_after FROM catalog_source_pauses WHERE source=?', (source,)).fetchone()
        return row[0] if row else 0

    def pause_perekrestok_branch(self, store_id, retry_after):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''INSERT INTO perekrestok_branch_pauses VALUES(?, ?)
                          ON CONFLICT(store_id) DO UPDATE SET retry_after=max(retry_after, excluded.retry_after)''',
                       (store_id,retry_after))

    def perekrestok_branch_retry_after(self, store_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT retry_after FROM perekrestok_branch_pauses WHERE store_id=?',(store_id,)).fetchone()
        return row[0] if row else 0

    def save_current_field_audit(self, expected, save, eligible):
        # A field update cannot race an address or cursor change.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT data FROM cursors WHERE id=?', (expected['id'],)).fetchone()
            if not found:
                return None
            current = self._read_row(found[0], observation_day(time.time()))
            if (current['last_attempt'] != expected['last_attempt'] or current['state'] != expected['state']
                    or not eligible(current)):
                return None
            return save()

    def save_perekrestok_label_audit(self, expected, save):
        return self.save_current_field_audit(expected, save, lambda current:
            current['status'] == 'complete' and perekrestok_cursor_eligible(current['state']))

    @staticmethod
    def _record_x5_details(db, cursor_id, generation, rows, allowed):
        values = [(cursor_id,generation,sku,identity,listed,json.dumps(anchor,ensure_ascii=False),
                   observed,json.dumps(detail,ensure_ascii=False) if detail is not None else None)
                  for sku,identity,listed,anchor,observed,detail in rows if sku in allowed]
        db.executemany('''INSERT INTO x5_detail_records
            (cursor_id,generation,sku,identity,listed_at,anchor,detail_observed_at,detail)
            VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(cursor_id,generation,sku,identity) DO UPDATE SET
                listed_at=excluded.listed_at,anchor=excluded.anchor,
                detail=CASE WHEN excluded.detail_observed_at IS NOT NULL AND
                    excluded.detail_observed_at>=COALESCE(x5_detail_records.detail_observed_at,-1)
                    AND NOT (COALESCE(json_extract(x5_detail_records.detail,'$.state'),'')='verified'
                        AND (COALESCE(json_extract(excluded.detail,'$.state'),'')='read_failed'
                          OR (COALESCE(json_extract(excluded.detail,'$.state'),'')='verified'
                            AND json_type(excluded.detail,'$.fields_checked') IS NULL
                            AND json_type(excluded.detail,'$.fields_retry') IS NULL
                            AND json_type(excluded.detail,'$.nutrition') IS NULL
                            AND json_type(excluded.detail,'$.photo') IS NULL
                            AND (json_type(x5_detail_records.detail,'$.fields_checked') IS NOT NULL
                              OR json_type(x5_detail_records.detail,'$.fields_retry') IS NOT NULL
                              OR json_type(x5_detail_records.detail,'$.nutrition') IS NOT NULL
                              OR json_type(x5_detail_records.detail,'$.photo') IS NOT NULL))))
                    THEN excluded.detail ELSE x5_detail_records.detail END,
                detail_observed_at=CASE WHEN excluded.detail_observed_at IS NOT NULL AND
                    excluded.detail_observed_at>=COALESCE(x5_detail_records.detail_observed_at,-1)
                    AND NOT (COALESCE(json_extract(x5_detail_records.detail,'$.state'),'')='verified'
                        AND (COALESCE(json_extract(excluded.detail,'$.state'),'')='read_failed'
                          OR (COALESCE(json_extract(excluded.detail,'$.state'),'')='verified'
                            AND json_type(excluded.detail,'$.fields_checked') IS NULL
                            AND json_type(excluded.detail,'$.fields_retry') IS NULL
                            AND json_type(excluded.detail,'$.nutrition') IS NULL
                            AND json_type(excluded.detail,'$.photo') IS NULL
                            AND (json_type(x5_detail_records.detail,'$.fields_checked') IS NOT NULL
                              OR json_type(x5_detail_records.detail,'$.fields_retry') IS NOT NULL
                              OR json_type(x5_detail_records.detail,'$.nutrition') IS NOT NULL
                              OR json_type(x5_detail_records.detail,'$.photo') IS NOT NULL))))
                    THEN excluded.detail_observed_at ELSE x5_detail_records.detail_observed_at END
            WHERE excluded.listed_at>=x5_detail_records.listed_at''',values)

    @staticmethod
    def _active_x5_details(db,row):
        active, ambiguous = {}, set()
        generation = row.get('x5_detail_generation')
        indexed = set(row.get('seen_ids',[]))
        if generation:
            saved = db.execute('''SELECT sku,identity,listed_at,anchor,detail,last_attempt_at,last_attempt_state
                FROM x5_detail_records WHERE cursor_id=? AND generation=?
                ORDER BY listed_at DESC,identity''',(row['id'],generation))
            for sku,identity,listed,raw_anchor,raw_detail,attempted,attempt_state in saved:
                if sku not in indexed:
                    continue
                if sku in active:
                    if listed == active[sku]['listed'] and identity != active[sku]['identity']:
                        ambiguous.add(sku)
                    continue
                anchor = json.loads(raw_anchor)
                detail = json.loads(raw_detail) if raw_detail else None
                if detail is not None:
                    detail = x5_detail_value(anchor,detail,time.time(),after_listing=False)
                active[sku] = {'identity':identity,'listed':listed,'anchor':anchor,'detail':detail,
                              'last_attempt_at':attempted,'last_attempt_state':attempt_state}
        for sku in ambiguous:
            active.pop(sku,None)
        return active

    @staticmethod
    def _x5_detail_record(sku,value):
        detail = value['detail']
        return {'sku':sku,**value['anchor'],'anchor':value['anchor'],
                'identity_key':value['identity'],'detail':detail,
                'detail_status':detail['state'] if detail else 'pending',
                'detail_observed_at':detail['observed_at'] if detail else None,
                'field_ready_at':x5_field_due(value)}

    def select_x5_details(self,queue_id,limit):
        if type(limit) is not int or limit <= 0:
            raise ValueError('x5_detail_limit_invalid')
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN')
            raw = db.execute('SELECT data FROM cursors WHERE id=?',(queue_id,)).fetchone()
            row = json.loads(raw[0]) if raw else None
            if not row or row['source']!='pyaterochka' or cursor_channel(row['state'])!='direct':
                return {'generation':None,'store':None,'records':[],'field_pending':0,'field_ready':0}
            clock = time.time()
            if row.get('read_day') != observation_day(clock):
                return {'generation':row.get('x5_detail_generation'),'store':row['state'].get('store'),
                        'records':[],'field_pending':0,'field_ready':0,'status':'index_day_changed'}
            pause = db.execute('SELECT retry_after FROM catalog_source_pauses WHERE source=?',('pyaterochka',)).fetchone()
            source_pause = pause[0] if pause else 0
            active = self._active_x5_details(db,row)
            pending = [(sku,value,due) for sku,value in active.items() if (due:=x5_field_due(value)) is not None]
            ready = [(sku,value) for sku,value,due in pending if max(due,source_pause)<=clock]
            ready.sort(key=lambda item:(0 if not item[1]['detail'] or item[1]['detail']['state']=='read_failed' else 1,
                                        item[1]['listed'],item[0]))
            future = [max(due,source_pause) for _,_,due in pending if max(due,source_pause)>clock]
            return {'generation':row.get('x5_detail_generation'),'store':row['state'].get('store'),
                    'records':[self._x5_detail_record(sku,value) for sku,value in ready[:limit]],
                    'field_pending':len(pending),'field_ready':len(ready),
                    'retry_after':min(future) if not ready and future else None}

    def save_x5_detail(self,queue_id,generation,record,detail):
        if not isinstance(record,dict) or not isinstance(detail,dict):
            return False
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            raw = db.execute('SELECT data FROM cursors WHERE id=?',(queue_id,)).fetchone()
            row = json.loads(raw[0]) if raw else None
            if (not row or row['source']!='pyaterochka' or cursor_channel(row['state'])!='direct'
                    or not generation or row.get('x5_detail_generation')!=generation
                    or row.get('read_day') != observation_day(time.time())):
                return False
            value = self._active_x5_details(db,row).get(record.get('sku'))
            if (value is None or value['identity']!=record.get('identity_key')
                    or value['listed']!=card_observed_time(record.get('listed_at'))
                    or value['anchor']!=record.get('anchor')):
                return False
            incoming = x5_detail_value(value['anchor'],detail,time.time())
            if incoming is None:
                return False
            observed = card_observed_time(incoming['observed_at'])
            previous = value['detail']
            previous_time = card_observed_time(previous.get('observed_at')) if previous else None
            if (previous_time is not None and observed<previous_time
                    or value['last_attempt_at'] is not None and observed<value['last_attempt_at']):
                return False
            saved = incoming
            if previous and previous['state']=='verified' and incoming['state']=='read_failed':
                saved = previous
            elif previous and previous['state']==incoming['state']=='verified':
                if observed==previous_time:
                    for field in ('nutrition','photo'):
                        if field not in incoming and field in previous:
                            saved[field] = previous[field]
                    if (not saved.get('basis_source_url') and previous.get('basis_source_url')
                            and saved.get('nutrition')==previous.get('nutrition')):
                        saved['basis_source_url'] = previous['basis_source_url']
                    if (previous.get('fields_checked') is True and not previous.get('fields_retry')
                            and incoming.get('fields_retry') is True):
                        saved['fields_checked'] = True
                        saved.pop('fields_retry',None)
                elif incoming.get('fields_retry') is True and 'photo' not in incoming and 'photo' in previous:
                    saved['photo'] = previous['photo']
            db.execute('''UPDATE x5_detail_records SET detail=?,detail_observed_at=?,
                last_attempt_at=?,last_attempt_state=? WHERE cursor_id=? AND generation=? AND sku=? AND identity=?''',
                (json.dumps(saved,ensure_ascii=False),card_observed_time(saved['observed_at']),observed,incoming['state'],
                 queue_id,generation,record['sku'],record['identity_key']))
            return True

    def x5_detail_progress(self, rows=None, *, include_records=False):
        rows = self.rows() if rows is None else rows
        clock = time.time()
        today = observation_day(clock)
        result = []
        with closing(sqlite3.connect(self.path)) as db:
            pause = db.execute('SELECT retry_after FROM catalog_source_pauses WHERE source=?',('pyaterochka',)).fetchone()
            source_pause = pause[0] if pause else 0
            for row in rows:
                if row['source'] != 'pyaterochka' or cursor_channel(row['state']) != 'direct':
                    continue
                generation = row.get('x5_detail_generation')
                historical = row.get('read_day') != today
                if historical and generation:
                    # The scheduler's view hides old index rows. The report can still show their dated fields.
                    saved = db.execute('SELECT data FROM cursors WHERE id=?',(row['id'],)).fetchone()
                    if saved:
                        archived = json.loads(saved[0])
                        if archived.get('x5_detail_generation') == generation and archived.get('read_day') == row.get('read_day'):
                            row = archived
                active = self._active_x5_details(db,row)
                indexed = set(row.get('seen_ids',[]))
                verified = sum(bool(value['detail'] and value['detail']['state']=='verified') for value in active.values())
                from .deep_catalog import kbju_complete
                from .product_media import verified_photo
                details = [value['detail'] for value in active.values() if value['detail'] and value['detail']['state']=='verified']
                # active has one record per SKU in this queue generation.
                # Shared bytes or URLs do not corroborate either exact variant.
                photos = [photo for detail in details if (photo:=verified_photo('pyaterochka',detail.get('photo')))]
                photo_hashes = Counter(photo['sha256'] for photo in photos)
                photo_urls = Counter(photo['url'] for photo in photos)
                field_due = [] if historical else [due for value in active.values() if (due:=x5_field_due(value)) is not None]
                summary = {'queue_id':row['id'],'store':row['state'].get('store'),'query':row['state']['query'],
                    'day':row.get('read_day'),'generation':generation,'scope':'addressed_search_index',
                    'historical':historical,
                    'index_skus':len(indexed),'usable_anchors':len(active),'verified_details':verified,
                    'pending':len(active)-verified,'index_without_anchor':len(indexed)-len(active),
                    'full_kbju':sum(kbju_complete(detail.get('nutrition')) for detail in details),
                    'working_photo':sum(photo_hashes[photo['sha256']]==1 and photo_urls[photo['url']]==1 for photo in photos),
                    'field_pending':len(field_due),
                    'field_ready':sum(max(due,source_pause)<=clock for due in field_due),
                    'assortment_total':None,'full_assortment_verified':False}
                if include_records:
                    summary['records'] = [self._x5_detail_record(sku,value) for sku,value in sorted(active.items())]
                    if historical:
                        for record in summary['records']:
                            record['field_ready_at'] = None
                result.append(summary)
        return result

    @staticmethod
    def key(state,request,*,legacy=False):
        if (category := lenta_category_id(state)) is not None:
            context = ('lenta', state['store']['id'], cursor_channel(state), state['scope'], category)
            return hashlib.sha256(json.dumps(context, ensure_ascii=False).encode()).hexdigest()[:24]
        if category := globus_cursor_scope(state) or perekrestok_cursor_scope(state) or perekrestok_candidate_scope(state):
            context = (state['source'], state['store']['id'], cursor_channel(state), *category)
            return hashlib.sha256(json.dumps(context, ensure_ascii=False).encode()).hexdigest()[:24]
        context=(state['source'],(state.get('store') or {}).get('id'),state.get('selected_address'),state['query'],request.location.model_dump())
        if not legacy:
            context+= (cursor_channel(state),)
        if state['source']=='krasnoe_beloe':
            context+= (state.get('kb_scope_key'),state.get('kb_manifest_day'),state.get('kb_selection_key'))
        if state['source']=='amwine':
            context+= (state.get('am_internal_id'),)
            if state.get('am_category'):
                context+= (state['am_category'],)
        if state['source']=='fixprice':
            context+= fixprice_cursor_scope(state)
        context+= bristol_cursor_scope(state) + magnolia_cursor_scope(state)
        return hashlib.sha256(json.dumps(context,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:24]

    def _find(self,db,state,request):
        found=db.execute('SELECT data FROM cursors WHERE id=?',(self.key(state,request),)).fetchone()
        if not found and cursor_channel(state)==cursor_channel({k:v for k,v in state.items() if k!='sales_channel'}):
            found=db.execute('SELECT data FROM cursors WHERE id=?',(self.key(state,request,legacy=True),)).fetchone()
        return json.loads(found[0]) if found else {}

    def current(self,request,state):
        with closing(sqlite3.connect(self.path)) as db:
            row=self._find(db,state,request)
        if not row:
            return None
        row['state'].setdefault('read_at',row['last_attempt'])
        return row

    def seed_lenta_category(self, rows, maintenance, *, clock, alongside=None):
        """Register one addressed section without treating registration as a read."""
        from .models import SearchRequest

        if (not source_policy('lenta')['scheduled_discovery']
                or not sales_scope_allowed('lenta',LENTA_PICKUP_CHANNEL)
                or max(self.source_retry_after('lenta'),maintenance.get('source_paused_until',{}).get('lenta',0))>clock):
            return None
        lenta_rows = [row for row in rows if row['source']=='lenta' and lenta_category_id(row['state']) is not None]
        with closing(sqlite3.connect(self.path)) as db, db:
            menus = [json.loads(data) for data, in db.execute('SELECT data FROM lenta_menus WHERE observed<=?',(clock,))]
            if alongside is not None:
                from .deep_catalog import branch_matches

                menus = [menu for menu in menus if branch_matches(menu['store'],alongside)]
            target = next_unread_category(menus,lenta_rows,maintenance.get('branch_paused_until',{}),clock)
            if target is None:
                return None
            menu, category, previous = target
            if (previous is None and alongside is None
                    and any(row['status']!='complete' and (due:=scheduled_at(row,maintenance)) is not None
                            and due<=clock for row in lenta_rows)):
                return None
            store = menu['store']
            query = f"раздел {category['category_id']}"
            request = SearchRequest(query=query,sources=['lenta'],location={
                **{field:store[field] for field in ('address','latitude','longitude')},'radius_m':100,
            })
            state = lenta_category_cursor(store,category,query) | {'read_at':clock,'offset':0,
                'product_ids':[],'lenta_menu_sha256':menu['menu_sha256']}
            if previous is not None:
                from .lenta_catalog import refresh_context

                if refresh := refresh_context(self.path.parent,state):
                    state['lenta_refresh'] = refresh
            row = {'id':self.key(state,request),'source':'lenta','state':state,'request':request.model_dump(),
                   'read_day':observation_day(clock),'seen_ids':[],'unique_products_read':0,'unresolved_ids':[],
                   'unresolved_days':{},'unresolved_reasons':{},'remaining_rows':None,'pages_read':0,
                   'status':'pending','last_error':None,'retry_after':0,'last_attempt':clock,
                   'full_assortment_verified':False}
            payload = json.dumps(row,ensure_ascii=False)
            if previous is None:
                changed = db.execute('INSERT OR IGNORE INTO cursors VALUES(?,?,?)',(row['id'],payload,clock))
            else:
                changed = db.execute('''UPDATE cursors SET data=?,updated=? WHERE id=? AND updated=?
                    AND EXISTS(SELECT 1 FROM lenta_menus WHERE store_id=? AND json_extract(data,'$.menu_sha256')=?)''',
                    (payload,clock,row['id'],previous['last_attempt'],store['id'],menu['menu_sha256']))
            return row if changed.rowcount else None

    @staticmethod
    def _perekrestok_category(db, store_id, category_id, sap=None):
        row = db.execute('''SELECT data FROM cursors
            WHERE json_extract(data,'$.source')=?
              AND json_extract(data,'$.state.scope')=?
              AND json_extract(data,'$.state.sales_channel')='direct'
              AND json_extract(data,'$.state.store.id')=?
              AND json_extract(data,'$.state.perekrestok_category.category_id')=?
              AND (?5 IS NULL OR json_extract(data,'$.state.perekrestok_category.selected_sap_id')=?5)
            ORDER BY updated DESC,id LIMIT 1''',(PEREKRESTOK,PEREKRESTOK_CATEGORY_SCOPE,store_id,category_id,sap)).fetchone()
        return json.loads(row[0]) if row else None

    def perekrestok_category(self, store_id, category_id, *, sap=None):
        with closing(sqlite3.connect(self.path)) as db:
            return self._perekrestok_category(db,store_id,category_id,sap)

    @staticmethod
    def _perekrestok_menu(db, store_id):
        row = db.execute('SELECT data FROM perekrestok_menus WHERE store_id=?',(store_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def perekrestok_menu(self, store_id):
        with closing(sqlite3.connect(self.path)) as db:
            return self._perekrestok_menu(db,store_id)

    def perekrestok_menu_receipt(self, store_id, job_id):
        if not job_id:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT new_candidates FROM perekrestok_menus WHERE store_id=? AND job_id=?',
                             (store_id,job_id)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _perekrestok_menu_rows(db, store_id):
        entries = db.execute('''SELECT id,data FROM cursors
            WHERE json_extract(data,'$.source')=?
              AND json_extract(data,'$.state.scope') IN (?,?)
              AND json_extract(data,'$.state.store.id')=?''',
            (PEREKRESTOK,PEREKRESTOK_CATEGORY_SCOPE,PEREKRESTOK_MENU_CANDIDATE,store_id))
        return {key:json.loads(data) for key,data in entries}

    def perekrestok_menu_candidate(self, store_id, category_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('''SELECT data FROM cursors
                WHERE json_extract(data,'$.source')=?
                  AND json_extract(data,'$.state.scope')=?
                  AND json_extract(data,'$.state.store.id')=?
                  AND json_extract(data,'$.state.perekrestok_category.category_id')=?
                  AND json_extract(data,'$.state.perekrestok_in_latest_menu')=1
                ORDER BY updated DESC,id LIMIT 1''',
                (PEREKRESTOK,PEREKRESTOK_MENU_CANDIDATE,store_id,category_id)).fetchone()
        return self._read_row(row[0],observation_day(time.time())) if row else None

    def register_perekrestok_menu(self, menu, *, job_id=None):
        from .continuation import same_branch
        from .models import Store

        stamp = time.time()
        store = menu['store']
        sap = menu['selected_sap_id']
        observed = datetime.fromisoformat(menu['observed_at']).timestamp()
        created = 0
        selected = set()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            prior = self._perekrestok_menu(db,store['id'])
            if prior:
                previous = datetime.fromisoformat(prior['observed_at']).timestamp()
                if observed==previous and prior!=menu:
                    raise ValueError('perekrestok_navigation_conflict')
                if observed<=previous:
                    return 0
            existing = self._perekrestok_menu_rows(db,store['id'])
            if any(row['state']['perekrestok_category']['selected_sap_id']==sap
                   and not same_branch(Store.model_validate(row['state']['store']),Store.model_validate(store))
                   for row in existing.values()):
                raise ValueError('perekrestok_navigation_branch_unverified')
            for entry in menu['categories']:
                category = entry | {'selected_sap_id':sap}
                state = {'source':PEREKRESTOK,'scope':PEREKRESTOK_MENU_CANDIDATE,'sales_channel':'direct',
                         'store':store,'perekrestok_category':category,'perekrestok_in_latest_menu':True,
                         'menu_observed_at':menu['observed_at'],'query':f"Раздел №{entry['category_id']}",'next_offset':0}
                request = category_request(state)
                key = self.key(state,request)
                selected.add(key)
                before = existing.get(key)
                if before and before['state']['scope']==PEREKRESTOK_CATEGORY_SCOPE:
                    continue
                if before:
                    row = before | {'state':state}
                else:
                    row = {'id':key,'source':PEREKRESTOK,'state':state,'request':request.model_dump(),
                           'pages_read':0,'seen_ids':[],'unique_products_read':0,'unresolved_ids':[],
                           'unresolved_days':{},'unresolved_reasons':{},'remaining_rows':None,
                           'status':'pending','retry_after':0,'last_attempt':stamp,'last_error':None,
                           'full_assortment_verified':False}
                    created += 1
                db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?,?)',(key,json.dumps(row,ensure_ascii=False),stamp))
            for key,row in existing.items():
                state = row['state']
                if perekrestok_candidate_scope(state):
                    if key in selected or state.get('perekrestok_in_latest_menu') is False:
                        continue
                    state['perekrestok_in_latest_menu'] = False
                else:
                    category = state['perekrestok_category']
                    superseded = category['selected_sap_id']!=sap
                    if superseded==bool(state.get('perekrestok_anchor_superseded')):
                        continue
                    state['perekrestok_anchor_superseded'] = superseded
                db.execute('UPDATE cursors SET data=?,updated=? WHERE id=?',(json.dumps(row,ensure_ascii=False),stamp,key))
            db.execute('INSERT OR REPLACE INTO perekrestok_menus VALUES(?,?,?,?,?)',
                       (store['id'],json.dumps(menu,ensure_ascii=False),observed,job_id,created))
        return created

    def perekrestok_menu_progress(self, store_id):
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute('BEGIN')
                menu = self._perekrestok_menu(db,store_id)
                if menu is None:
                    return None
                existing = self._perekrestok_menu_rows(db,store_id)
        sap = menu['selected_sap_id']
        rows = {state['perekrestok_category']['category_id']:row for row in existing.values()
                if (state := row['state'])['perekrestok_category']['selected_sap_id']==sap}
        categories = []
        for item in menu['categories']:
            row = rows[item['category_id']]
            checked = row['state']['scope']==PEREKRESTOK_CATEGORY_SCOPE
            categories.append(item | {'queue_id':row['id'],'status':row['status'],'addressed_feed_observed':checked,
                                      'retry_after':row['retry_after']})
        return menu | {'categories':categories,'navigation_candidates':len(categories),
                       'addressed_categories':sum(item['addressed_feed_observed'] for item in categories)}

    def pause_perekrestok_menu_candidate(self, candidate, reason, retry_after):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT data FROM cursors WHERE id=?',(candidate['id'],)).fetchone()
            today = observation_day(time.time())
            if not found or self._read_row(found[0],today)!=candidate:
                return False
            row = json.loads(found[0])
            row.update(status='paused',last_error=reason,retry_after=retry_after,last_attempt=time.time())
            db.execute('UPDATE cursors SET data=?,updated=? WHERE id=?',
                       (json.dumps(row,ensure_ascii=False),row['last_attempt'],candidate['id']))
        return True

    def save_perekrestok_category(self, request, state, depth=None, *, expected=None, error=None,
                                 restart=False, source_blocked=False, require_unstarted=False,
                                 expected_candidate=None, menu=None, expected_refresh_anchor=None):
        key = self.key(state,request)
        stamp = time.time()
        observed_at = state['read_at']
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            current_menu = self._perekrestok_menu(db,state['store']['id'])
            if require_unstarted:
                if current_menu!=menu:
                    return None
                category = state['perekrestok_category']['category_id']
                sap = menu['selected_sap_id'] if menu else None
                if existing := self._perekrestok_category(db,state['store']['id'],category,sap):
                    return existing
                if expected_candidate:
                    found = db.execute('SELECT data FROM cursors WHERE id=?',(key,)).fetchone()
                    if not found or self._read_row(found[0],observation_day(stamp))!=expected_candidate:
                        return None
            old = self._find(db,state,request)
            if expected is not None and (old.get('last_attempt')!=expected
                                         or not perekrestok_cursor_eligible(old.get('state') or {})):
                return None
            if expected_refresh_anchor is not None:
                saved = old.get('state') or {}
                if (current_menu != menu or old.get('status') != 'complete' or saved.get('next_offset') is not None
                        or perekrestok_refresh_anchor(saved.get('perekrestok_category') or {}) != expected_refresh_anchor):
                    return None
            if depth:
                progress = CatalogProgress(self.path.parent)
                previous = progress.saved_pass(PEREKRESTOK,state['store']['id'],'direct','',depth['pass_context']) or {}
                previous_state = old.get('state') or {}
                previous_category = previous.get('published_category') or {}
                last_read = previous.get('last_attempt_at',0)
                if perekrestok_cursor_scope(previous_state) and previous_state.get('read_at',0) >= last_read:
                    last_read = previous_state['read_at']
                    previous_category = previous_state['perekrestok_category']
                if observed_at < last_read:
                    return old
                fingerprint = depth['published_category']['report_fingerprint']
                if observed_at == last_read:
                    if previous_category.get('report_fingerprint') != fingerprint:
                        raise ValueError('category_progress_conflicting_observation')
                    if perekrestok_cursor_scope(previous_state):
                        return old
                else:
                    self._commit_batch(db,'perekrestok-category:'+fingerprint,stamp,depth=depth)
            elif not old:
                return None
            if restart:
                state = {**state,'offset':0,'next_offset':0}
            if current_menu and current_menu['selected_sap_id']!=state['perekrestok_category']['selected_sap_id']:
                state = state | {'perekrestok_anchor_superseded':True}
            status = 'paused' if error and not restart else 'complete' if state['next_offset'] is None else 'pending'
            retry_after = stamp+CURSOR_FAILURE_COOLDOWN if status == 'paused' else 0
            if source_blocked:
                self._pause_source(db,PEREKRESTOK,retry_after)
            ids = state['category_seen_ids']
            row = {
                'id':key,'source':PEREKRESTOK,'state':state,'request':request.model_dump(),
                'pages_read':len(state['perekrestok_category']['windows']),'seen_ids':ids,
                'unique_products_read':len(ids),'read_day':observation_day(observed_at),
                'unresolved_ids':[],'unresolved_days':{},'unresolved_reasons':{},'remaining_rows':None,
                'status':status,'retry_after':retry_after,'last_attempt':stamp,'last_error':error,
                'full_assortment_verified':False,
            }
            db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?,?)',(key,json.dumps(row,ensure_ascii=False),stamp))
        return row

    def register_magnolia_categories(self, request, store, categories, menu):
        """Register page-one work together, without creating an observation."""
        from .continuation import same_branch
        from .models import SearchRequest, Store

        stamp = time.time()
        location = request.location.model_dump()
        store_data = store.model_dump()
        candidates = []
        for category in categories:
            path = category['path']
            query = SearchRequest(query=path, location=request.location, sources=['magnolia'])
            url = MAGNOLIA_BASE + path
            state = {'source':'magnolia','store':store_data,'sales_channel':'direct','scope':MAGNOLIA_CATEGORY_SCOPE,
                     'query':path,'magnolia_category':category,'page':1,'next_page':1,'page_url':url,'next_url':url,
                     'product_ids':[],'pages_read':0,'read_at':stamp}
            magnolia_cursor_scope(state)
            key = self.key(state, query)
            row = {'id':key,'source':'magnolia','state':state,'request':query.model_dump(),
                   'read_day':observation_day(stamp),'seen_ids':[],'unique_products_read':0,
                   'unresolved_ids':[],'unresolved_days':{},'unresolved_reasons':{},'remaining_rows':None,
                   'pages_read':0,'status':'pending','last_error':None,'retry_after':0,'last_attempt':stamp,
                   'full_assortment_verified':False}
            candidates.append((category, row))

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT data,observed FROM magnolia_menus WHERE store_id=?',(store.id,)).fetchone()
            if previous and (previous[1]>stamp or not same_branch(Store.model_validate(json.loads(previous[0])['store']),store)):
                raise ValueError('category_branch_changed')
            navigation = {'store':store_data,'paths':menu}
            db.execute('INSERT OR REPLACE INTO magnolia_menus VALUES(?,?,?)',
                       (store.id,json.dumps(navigation,ensure_ascii=False),stamp))
            existing = {}
            for data, in db.execute('''
                SELECT data FROM cursors
                WHERE json_extract(data, '$.source')='magnolia'
                  AND json_extract(data, '$.state.store.id')=?
                  AND json_extract(data, '$.state.magnolia_category.path') IS NOT NULL
                ORDER BY updated DESC, id
            ''', (store.id,)):
                saved = json.loads(data)
                state = saved['state']
                if saved['request']['location'] == location and cursor_channel(state) == 'direct':
                    existing.setdefault(state['magnolia_category']['path'], saved)
            queued = []
            for category, row in candidates:
                # Direct searches may have already registered the same path under its title.
                prior = existing.get(category['path'])
                if prior:
                    if not same_branch(Store.model_validate(prior['state']['store']), store):
                        raise ValueError('category_branch_changed')
                    if prior['state']['magnolia_category'] == category:
                        row = prior
                    else:
                        # The reader checks the published heading on every page.
                        # A renamed category needs a new page-one observation.
                        row.update(id=prior['id'], request=prior['request'])
                        row['state']['query'] = prior['state']['query']
                        if prior.get('retry_after',0) > stamp:
                            row.update(status='paused', retry_after=prior['retry_after'],
                                       last_error=prior['last_error'])
                        db.execute('UPDATE cursors SET data=?, updated=? WHERE id=?',
                                   (json.dumps(row,ensure_ascii=False),stamp,row['id']))
                else:
                    db.execute('INSERT INTO cursors VALUES(?,?,?)', (row['id'], json.dumps(row,ensure_ascii=False), stamp))
                queued.append({'path':category['path'],'title':category['title'],'queue_id':row['id'],
                               'created':prior is None,'status':row['status']})
        return queued

    def magnolia_menu_progress(self, store_id, rows, passes):
        from .continuation import same_branch
        from .models import Store

        with closing(sqlite3.connect(self.path)) as db:
            stored = db.execute('SELECT data,observed FROM magnolia_menus WHERE store_id=?',(store_id,)).fetchone()
        if not stored:
            return None
        navigation = json.loads(stored[0])
        paths = navigation['paths']
        store = Store.model_validate(navigation['store'])

        def category_in_menu(category):
            path = category.get('path')
            chain = category.get('path_titles') or ()
            return (path in paths and category.get('title') == paths[path] and chain
                    and all(paths.get(entry['path']) == entry['title'] for entry in chain))

        registered = {row['state']['magnolia_category']['path'] for row in rows if row['source'] == 'magnolia'
                      and (category := row['state'].get('magnolia_category')) and category_in_menu(category)
                      and cursor_channel(row['state']) == 'direct'
                      and same_branch(Store.model_validate(row['state']['store']),store)}
        completed = {entry['published_category']['path'] for entry in passes if entry['source'] == 'magnolia'
                     and entry['channel'] == 'direct' and entry['scope'] == MAGNOLIA_CATEGORY_SCOPE
                     and entry['complete'] and entry['fresh']
                     and (category := entry.get('published_category')) and category_in_menu(category)
                     and same_branch(Store.model_validate(entry['store']),store)}
        return {'scope':'published_network_navigation','store':navigation['store'],'observed_at':stored[1],
                'published_navigation_count':len(paths),'registered_categories':len(registered),
                'completed_fresh_categories':len(completed),
                'navigation_sha256':hashlib.sha256(json.dumps(paths,ensure_ascii=False,sort_keys=True).encode()).hexdigest(),
                'full_assortment_verified':False}

    def register_globus_categories(self, request, store, report, paths=None, *, refresh_completed=True):
        from .continuation import same_branch
        from .globus_catalog import category_arguments
        from .models import SearchRequest, Store

        entries, fingerprint = globus_menu_projection(report)
        read_at = card_observed_time(report.get('observed_at'))
        stamp = time.time()
        if (report.get('store_id') != store.id or not normalized_address(store.address)
                or read_at is None or not 0 <= stamp - read_at <= 300):
            raise ValueError('globus_navigation_unverified')
        by_path = {category['path']:category for category in entries}
        selected = (list(dict.fromkeys(category_arguments(path)['url'] for path in paths))
                    if paths is not None else [category['path'] for category in entries
                                               if category['read_scope'] in {'category_path','promotion_group'}])
        if any(path not in by_path for path in selected):
            raise ValueError('globus_category_not_in_menu')
        if any(by_path[path]['read_scope'] not in {'category_path','promotion_group'} for path in selected):
            raise ValueError('globus_grouped_facet_unverified')
        public_store = store.model_dump()
        menu = {'store':public_store,'observed_at':report['observed_at'],'fingerprint':fingerprint,
                'entries':entries,'category_revision_verified':False}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            saved = db.execute('SELECT data,observed FROM globus_menus WHERE store_id=?',(store.id,)).fetchone()
            previous_menu = json.loads(saved[0]) if saved else {}
            if saved and (saved[1] > read_at or not same_branch(Store.model_validate(previous_menu['store']), store)):
                raise ValueError('globus_navigation_context_changed')
            existing, all_existing = {}, []
            for raw, in db.execute('''SELECT data FROM cursors WHERE json_extract(data,'$.source')='globus'
                AND json_extract(data,'$.state.store.id')=? ORDER BY updated DESC,id DESC''', (store.id,)):
                row = json.loads(raw)
                state = row['state']
                if not same_branch(Store.model_validate(state['store']), store):
                    raise ValueError('globus_navigation_context_changed')
                existing.setdefault(state['globus_category']['path'], row)
                all_existing.append(row)
            menu['all_paths_registered'] = paths is None or (
                previous_menu.get('all_paths_registered') is True and previous_menu['fingerprint'] == fingerprint)
            db.execute('INSERT OR REPLACE INTO globus_menus VALUES(?,?,?)',
                       (store.id,json.dumps(menu,ensure_ascii=False),read_at))
            for row in all_existing:
                path = row['state']['globus_category']['path']
                published = (path in by_path and by_path[path]['read_scope'] in {'category_path','promotion_group'}
                             and row['state']['globus_category'] == by_path[path])
                if row['state'].get('globus_in_menu',True) != published:
                    row['state']['globus_in_menu'] = published
                    db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(row,ensure_ascii=False),row['id']))
            queued = []
            for path in selected:
                category = by_path[path]
                prior = existing.get(path)
                if prior and prior['state']['globus_category'] != category:
                    prior = None
                if prior and (not refresh_completed or prior['status'] != 'complete'
                              or stamp-prior['last_attempt'] < 86400):
                    row = prior
                else:
                    query = SearchRequest(query='категория '+str(category['id']),location=request.location,sources=['globus'])
                    state = {'source':'globus','store':public_store,'sales_channel':'direct','scope':GLOBUS_CATEGORY_SCOPE,
                             'query':query.query,'globus_category':category,'globus_in_menu':True,
                             'globus_generation':uuid4().hex,'offset':0,'next_offset':0,'product_ids':[],
                             'seen_ids':[],'pages_read':0,'read_at':stamp}
                    row = {'id':self.key(state,query),'source':'globus','state':state,'request':query.model_dump(),
                           'read_day':observation_day(stamp),'seen_ids':[],'unique_products_read':0,'unresolved_ids':[],
                           'unresolved_days':{},'unresolved_reasons':{},'remaining_rows':None,'pages_read':0,
                           'status':'pending','last_error':None,'retry_after':0,'last_attempt':stamp,
                           'full_assortment_verified':False}
                    db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?,?)',
                               (row['id'],json.dumps(row,ensure_ascii=False),stamp))
                queued.append({'id':category['id'],'path':path,'title':category['title'],'queue_id':row['id'],
                               'created':prior is None,'status':row['status']})
        return queued

    def globus_menu_timestamps(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute('''SELECT store_id,observed FROM globus_menus
                WHERE json_extract(data,'$.all_paths_registered')=1'''))

    def globus_menu_progress(self, store_id, *, passes=None):
        from .continuation import same_branch
        from .models import Store

        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN')
            found = db.execute('SELECT data FROM globus_menus WHERE store_id=?',(store_id,)).fetchone()
            if not found:
                return None
            menu = json.loads(found[0])
            menu_store = Store.model_validate(menu['store'])
            targets = {entry['path']:entry for entry in menu['entries'] if entry['read_scope'] != 'grouped_facet'}
            rows = {}
            for raw, in db.execute('''
                SELECT data FROM cursors WHERE json_extract(data,'$.source')='globus'
                    AND json_extract(data,'$.state.sales_channel')='direct'
                    AND json_extract(data,'$.state.store.id')=? ORDER BY updated DESC,id DESC''',(store_id,)):
                row = json.loads(raw)
                state = row['state']
                category = state.get('globus_category') or {}
                path = category.get('path')
                if (state.get('scope') == GLOBUS_CATEGORY_SCOPE and state.get('globus_in_menu') is not False
                        and category == targets.get(path) and same_branch(Store.model_validate(state['store']), menu_store)):
                    rows.setdefault(path,row)
        statuses = Counter()
        scoped_statuses = {scope:Counter() for scope in ('category_path','promotion_group','grouped_facet')}
        union = set()
        memberships = 0
        entries = menu.pop('entries')
        for category in entries:
            if category['read_scope'] == 'grouped_facet':
                statuses['grouped_facet_unverified'] += 1
                scoped_statuses['grouped_facet']['grouped_facet_unverified'] += 1
                continue
            if row := rows.get(category['path']):
                statuses[row['status']] += 1
                scoped_statuses[category['read_scope']][row['status']] += 1
                ids = row['state'].get('seen_ids') or []
                union.update(ids)
                memberships += len(ids)
            else:
                statuses['not_queued'] += 1
                scoped_statuses[category['read_scope']]['not_queued'] += 1
        ordinary = scoped_statuses['category_path']
        result = {**menu,'navigation_entries':sum(statuses.values()),'entry_statuses':dict(statuses),
                  'read_scope_statuses':{scope:dict(counts) for scope,counts in scoped_statuses.items()},
                  'ordinary_sections':{'completed':ordinary['complete'],'total':sum(ordinary.values())},
                  'unique_catalog_skus_observed':len(union),'overlapping_memberships':memberships-len(union),
                  'full_assortment_verified':False}
        if passes is not None:
            category_passes = []
            for catalog_pass in passes:
                if (catalog_pass['source'] != 'globus' or catalog_pass['channel'] != 'direct'
                        or catalog_pass.get('scope') != GLOBUS_CATEGORY_SCOPE):
                    continue
                category = catalog_pass.get('published_category') or {}
                row = rows.get(category.get('path'))
                if row is None:
                    continue
                state = row['state']
                if (category == {**state['globus_category'],'generation':state['globus_generation']}
                        and same_branch(Store.model_validate(catalog_pass['store']),Store.model_validate(state['store']))
                        and catalog_pass['unique_products_read'] == len(state['seen_ids'])):
                    category_passes.append(catalog_pass)
            from .globus_hierarchy import complete_section_observations, hierarchy_progress
            result['category_passes'] = category_passes
            evidence = complete_section_observations(self.path.parent/'catalog-progress.sqlite3',category_passes,rows)
            result['category_hierarchy'] = hierarchy_progress(entries,evidence)
        return result

    @staticmethod
    def _commit_batch(db, batch_id, stamp, *, depth=None, offers=(), observation=None):
        from .progress import current_job_id
        prices = [offer.model_dump(mode='json') for offer in offers if offer.store_context_verified
                  and offer.store and not offer.price_is_reference_only and not offer.cache_hit]
        db.execute('INSERT INTO catalog_batches VALUES(?,?,?,?,?,?,?)',
                   (batch_id, current_job_id.get(), stamp, json.dumps(depth) if depth else None,
                    json.dumps(prices, ensure_ascii=False), not depth, not prices))
        if observation:
            request, result = observation
            safe_result = result.model_dump(include={'source','status','read_method','observed_at',
                'truncated','error_code','stores','offers'}, mode='json')
            safe_result['browser_evidence'] = {'branches': result.browser_evidence.get('branches', [])}
            if result.catalog_price_evidence:
                safe_result['catalog_price_evidence'] = [offer.model_dump(mode='json')
                                                          for offer in result.catalog_price_evidence]
            db.execute('INSERT INTO catalog_observations VALUES(?,?)',
                       (batch_id, json.dumps([request.model_dump(mode='json'), safe_result], ensure_ascii=False)))
        db.execute('DELETE FROM catalog_batches WHERE depth_done AND events_done AND created<? '
                   'AND id NOT IN (SELECT batch_id FROM catalog_observations)',
                   (stamp-7*86400,))

    def batches(self, *, pending=None, job_id=None, limit=32):
        condition = {'depth': 'depth_done=0', 'events': 'events_done=0'}.get(pending, '1')
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(f'''SELECT id,job_id,created,depth,offers,events_done FROM catalog_batches
                WHERE {condition} AND (? IS NULL OR job_id=?) ORDER BY rowid LIMIT ?''',
                (job_id, job_id, limit)).fetchall()
        return [{'id': key, 'job_id': job, 'created': created, 'depth': json.loads(depth) if depth else None,
                 'offers': json.loads(prices), 'events_done': bool(events_done)}
                for key, job, created, depth, prices, events_done in rows]

    def acknowledge_batch(self, batch_id, projection):
        field = {'depth': 'depth_done', 'events': 'events_done'}[projection]
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute(f'UPDATE catalog_batches SET {field}=1 WHERE id=?',(batch_id,))

    def _dixy_category_batches(self):
        with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            return db.execute('''SELECT id,depth,depth_done FROM catalog_batches
                WHERE json_extract(depth,'$.source')='dixy'
                  AND json_extract(depth,'$.scope')='network_index_then_store_article_prices'
                  AND json_type(depth,'$.sku_card_observations')='object'
                  AND json_type(depth,'$.sku_categories')='object' ''').fetchall()

    def project_depth(self, limit=32):
        batches = self.batches(pending='depth', limit=limit)
        migrations_pending = not (self._dixy_categories_recovered and self._dixy_legacy_prices_recovered)
        progress = CatalogProgress(self.path.parent) if batches or migrations_pending else None
        if batches:
            for batch in batches:
                depth = batch['depth']
                if 'branch_depths' in depth:
                    for entry in depth['branch_depths']:
                        receipt = batch['id']+':'+entry['store']['id']
                        if depth.get('separate_scopes'):
                            receipt += ':'+entry['scope']
                        progress.record(**entry,batch_id=receipt)
                elif depth.pop('price_evidence_only',False):
                    progress.record_price_evidence(**depth,batch_id=batch['id'])
                else:
                    progress.record(**depth,batch_id=batch['id'])
                self.acknowledge_batch(batch['id'], 'depth')
        if not self._dixy_categories_recovered:
            self._dixy_categories_recovered = progress.recover_dixy_card_categories(self._dixy_category_batches)
        if not self._dixy_legacy_prices_recovered:
            from .dixy_legacy_prices import recover

            self._dixy_legacy_prices_recovered = recover(progress.path, self.path)

    def project_observations(self, limit=32):
        from .coverage_journal import CoverageJournal
        from .models import SearchRequest, SourceResult
        from .price_history import PriceHistory

        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('SELECT batch_id,payload FROM catalog_observations ORDER BY rowid LIMIT ?', (limit,)).fetchall()
        if not rows:
            return
        coverage = CoverageJournal(self.path.parent)
        history = PriceHistory(self.path.parent)
        for batch_id, payload in rows:
            request, result = json.loads(payload)
            request = SearchRequest.model_validate(request)
            result = SourceResult.model_validate(result)
            coverage.record(request, result)
            history.record(request, result)
            with closing(sqlite3.connect(self.path)) as db,db:
                db.execute('DELETE FROM catalog_observations WHERE batch_id=?', (batch_id,))

    def record(self,request,state,*,advance=False,pages_read=None,error=None,restart_index=False,
               offers=(),observation=None,catalog_result=None):
        if state['source'] not in {'pyaterochka','ozon_fresh','dixy','perekrestok','lenta','magnolia','krasnoe_beloe','bristol','winelab','amwine','fixprice','globus'}:return
        if not sales_scope_allowed(state['source'], cursor_channel(state)):
            return
        if perekrestok_cursor_scope(state):
            return
        globus_category = globus_cursor_scope(state)
        if globus_category and not advance:
            return
        bristol_category = bristol_cursor_scope(state)
        magnolia_category = magnolia_cursor_scope(state)
        lenta_category = lenta_category_id(state)
        if lenta_category is not None and not advance:
            return
        bristol_cards = None
        if bristol_category and 'bristol_category_cards' in state:
            state = state.copy()
            bristol_cards = state.pop('bristol_category_cards')
        key=self.key(state,request)
        stamp=time.time()
        observed_at=state.get('read_at',stamp)
        day=observation_day(observed_at)
        following=cursor_position(state,following=True)
        processed=processed_ids(state)
        pages_read=state.get('pages_read',1) if pages_read is None else pages_read
        published_category = None
        if lenta_category is not None:
            published_category = lenta_category_read_evidence(state)
            if pages_read and following is None and not published_category['head_verified']:
                raise ValueError('lenta_category_head_unverified')
        elif state['source']=='fixprice':
            fixprice_progress(state)
            if state['scope']==FIXPRICE_CATEGORY_SCOPE:
                published_category = fixprice_published_category(state)
        elif bristol_category:
            category_id, slug = bristol_category[1:3]
            title = state.get('bristol_category_title')
            if type(category_id) is not int or not isinstance(title,str) or not title or not isinstance(slug,str) or not slug:
                raise ValueError('bristol_category_context_unverified')
            published_category = {'category_id':category_id,'title':title,'slug':slug,
                                  'head_verified':state.get('bristol_category_head_verified') is True}
            parent_id = state.get('bristol_category_parent_id')
            if parent_id is not None:
                parent_title = state.get('bristol_category_parent_title')
                if (type(parent_id) is not int or parent_id<=0 or parent_id==category_id
                        or not isinstance(parent_title,str) or not parent_title):
                    raise ValueError('bristol_category_context_unverified')
                published_category.update(parent_id=parent_id, parent_title=parent_title)
            if menu := bristol_published_menu(state,published_category,observed_at):
                published_category['bristol_food_menu'] = menu
            if following is None and not published_category['head_verified']:
                error = error or 'bristol_category_head_unverified'
        elif magnolia_category:
            published_category = dict(state['magnolia_category'])
            if native_id := state.get('magnolia_native_category_id'):
                published_category['native_category_id'] = native_id
        elif globus_category:
            published_category = dict(state['globus_category'])
            published_category['generation'] = state['globus_generation']
        error=error or state.get('stop_reason')
        x5_rows = x5_window_details(state,observation[1] if observation else catalog_result,stamp)
        branch_prices = None
        branch_cards = None
        if state['source']=='pyaterochka' and cursor_channel(state)=='direct' and pages_read:
            branch_prices = x5_window_prices(state,observation[1] if observation else catalog_result,x5_rows)
            branch_cards = x5_window_stock(state,x5_rows,observed_at)
        ozon_delivery = (state['source']=='ozon_fresh' and cursor_channel(state)=='delivery_catalog'
                         and not state.get('store') and bool(state.get('selected_address')))
        listing_batch = None
        city_depth = None
        if state['source']=='krasnoe_beloe' and not advance:
            city_depth = kb_city_category_depth(state, catalog_result, observed_at)
        if (state['source'] in {'bristol','winelab','amwine','fixprice'}
                or (magnolia_category or globus_category or lenta_category is not None) and pages_read):
            if state['source']=='amwine':
                state = {**state, 'scope': 'category_then_branch_cards' if state.get('am_category') else
                         'suggestions_then_branch_cards'}
            elif state['source'] != 'fixprice' and not (
                    bristol_category or magnolia_category or globus_category or lenta_category is not None):
                state = {**state, 'scope': 'search_results'}
            result = observation[1] if observation else catalog_result
            if (state['source']=='amwine' and state.get('am_category') and state.get('am_listing_batch')
                    and result is not None and result.source=='amwine' and not result.cache_hit
                    and result.status in {'ok','partial'} and result.read_method!='access_check'
                    and any(row.get('am_listing_batch') == state['am_listing_batch']
                            and row.get('am_internal_id') == state.get('am_internal_id')
                            and row.get('am_category') == state['am_category']
                            and (row.get('store') or {}).get('id') == state['store']['id']
                            for row in result.browser_evidence.get('pagination',[]) if isinstance(row,dict))):
                listing_batch = state['am_listing_batch']
            if result is not None and state['source'] == 'bristol':
                error = error or result.error_code or (result.status if result.status not in {'ok','partial'} else None)
            articles = set(processed)
            accepted = exact_branch_price_offers(state, result, articles)
            branch_prices = exact_branch_price_evidence(accepted)
            if state['source']=='amwine':
                branch_cards = am_card_observations(state,result,articles,observed_at)
            elif (bristol_category and pages_read and isinstance(bristol_cards, dict)
                  and (published_category or {}).get('bristol_food_menu')
                  and result is not None and result.source=='bristol' and result.status=='partial'
                  and result.read_method=='native_browser' and not result.cache_hit
                  and any(store.model_dump() == state['store'] for store in result.stores)):
                branch_cards = {sku:bristol_cards[sku] for sku in articles & bristol_cards.keys()}
            elif state['source']=='winelab' and pages_read:
                branch_cards = winelab_stock_observations(state,result,articles,observed_at)
            elif state['source']=='fixprice' and state['scope']==FIXPRICE_CATEGORY_SCOPE:
                branch_cards = fixprice_category_stock(state,result,articles,observed_at)
            elif globus_category:
                branch_cards = globus_status_cards(state,result,articles)
            gaps = {sku:state.get('unresolved_reasons',{}).get(sku,'price_evidence_missing')
                    for sku in articles-branch_prices.keys()}
            if state['source'] not in {'amwine','fixprice'} or pages_read:
                unresolved = {sku for sku,reason in gaps.items()
                              if state['source']!='fixprice' or reason!='outside_food_scope'}
                state.update(unresolved_product_ids=sorted(unresolved),unresolved_reasons=gaps)
            if error in {'request_budget','time_limit'}:
                error = None
            accepted_ids = {id(offer) for offer in accepted}
            offers = [offer for offer in offers if id(offer) in accepted_ids]
            if observation:
                safe = result.model_copy(update={
                    'offers': [offer for offer in result.offers if id(offer) in accepted_ids],
                    'catalog_price_evidence': [offer for offer in result.catalog_price_evidence if id(offer) in accepted_ids]})
                observation = observation[0], safe
        if ozon_delivery and pages_read:
            result = observation[1] if observation else catalog_result
            branch_cards, branch_prices, accepted_ids = ozon_delivery_batch(request, state, result, observed_at)
            offers = [offer for offer in offers if id(offer) in accepted_ids]
            if observation:
                safe = result.model_copy(update={
                    'offers': [offer for offer in result.offers if id(offer) in accepted_ids],
                    'catalog_price_evidence': [offer for offer in result.catalog_price_evidence if id(offer) in accepted_ids]})
                observation = observation[0], safe
        if pages_read and is_dixy_budget_checkpoint(state, error):
            error = None
        position=cursor_position(state)
        identity = [key, observed_at, position, following, processed]
        if globus_category:
            identity.append(state['globus_generation'])
        if listing_batch is not None:
            identity.append(listing_batch)
        if city_depth is not None:
            identity.append([city_depth['pass_context'],city_depth['observed_at'],city_depth['ids']])
        menu = (published_category or {}).get('menu')
        if menu:
            identity.append(menu['fingerprint'])
        batch_id=hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            old=self._find(db,state,request)
            previous_read = (old.get('state') or {}).get('read_at', old.get('last_attempt'))
            if previous_read is not None and observed_at < previous_read:
                # This also protects zero-page failures and explicit restart
                # checkpoints from delayed responses of the preceding read.
                return old
            if (pages_read or listing_batch or city_depth) and db.execute('SELECT 1 FROM catalog_batches WHERE id=?',(batch_id,)).fetchone():
                return old
            x5_pause = x5_access_retry_after(state,error,stamp)
            if x5_pause:
                # A fresh initial search may retain an older, further cursor.
                # Its access refusal must still gate every cursor of the source.
                self._pause_source(db,'pyaterochka',x5_pause)
            old_key=old.get('id')
            old_store=old.get('state',{}).get('store') or {}
            store=state.get('store') or {}
            same_address=normalized_address(old_store.get('address'))==normalized_address(store.get('address'))
            if old and same_address and state['source']=='pyaterochka' and cursor_channel(state)=='direct' and not pages_read and error and not restart_index:
                # An access failure advances cooldown, without replacing an accepted address window.
                saved_state = {key:value for key,value in old['state'].items() if key != 'read_failure'}
                if failure := state.get('read_failure'):
                    saved_state['read_failure'] = failure
                retry_after = max(old.get('retry_after',0), stamp+CURSOR_FAILURE_COOLDOWN, x5_pause)
                old.update(state=saved_state, status='paused', last_error=error, last_attempt=stamp, retry_after=retry_after)
                db.execute('UPDATE cursors SET data=?,updated=? WHERE id=?',(json.dumps(old,ensure_ascii=False),stamp,old['id']))
                return old
            unresolved=unresolved_days(old) if same_address else {}
            reasons=unresolved_reasons(old, unresolved)
            saved_dixy = old if same_address else {}
            x5_generation = (old.get('x5_detail_generation')
                if old.get('read_day')==day and same_address and not restart_index else None)
            if state['source']=='pyaterochka' and not x5_generation:
                x5_generation = uuid4().hex
            # Keep the existing continuation when the first page is repeated with the same menu.
            if old and not advance:
                new_menu_pass = bool(menu and position==0 and pages_read
                                     and menu['fingerprint'] !=
                                     (fixprice_published_category(old['state']).get('menu') or {}).get('fingerprint'))
                bristol_menu = (published_category or {}).get('bristol_food_menu')
                if bristol_menu and position==0 and pages_read:
                    previous = old['state']
                    previous_menu = previous.get('bristol_food_menu') or {}
                    new_menu_pass = (bristol_menu['fingerprint'] != previous_menu.get('fingerprint')
                        or not same_address
                        or any(state.get(field) != previous.get(field) for field in
                               ('shop_id','community_id','bristol_category_head_variants')))
                old_city = old['state'].get('kb_city_category') or {}
                new_city_pass = bool(city_depth and city_depth['complete'] and
                                     (not old_city.get('complete') or old_city.get('ids') != city_depth['ids']))
                if not (new_menu_pass or new_city_pass) and (old.get('status')!='complete' or stamp-old.get('last_attempt',0)<86400):
                    if state['source']=='pyaterochka' and x5_rows and same_address and old.get('read_day')==day:
                        self._record_x5_details(db,old['id'],x5_generation,x5_rows,set(old.get('seen_ids',[])))
                        old['x5_detail_generation'] = x5_generation
                        db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(old,ensure_ascii=False),old['id']))
                    return
                old={}
            if state['source']=='fixprice' and pages_read and not restart_index:
                fixprice_progress(state,old.get('state'))
            if globus_category and pages_read:
                validate_globus_batch(state,old.get('state'),pages_read)
                state.update(seen_ids=sorted(set(old['state']['seen_ids']) | set(processed)))
            if listing_batch is not None:
                listing_batch = am_listing_progress(state, None if restart_index else old.get('state'))
            amwine_card_slots = None
            if state['source']=='amwine' and state.get('am_category'):
                if pages_read or (listing_batch and listing_batch['complete']):
                    amwine_card_slots = amwine_card_progress(state,old.get('state'),position,following,pages_read,
                        processed,branch_cards,listing_validated=listing_batch is not None)
                state.pop('am_listing_batch',None)
            same_day=old.get('read_day')==day and same_address and not restart_index
            if lenta_category is not None and pages_read and position == 0:
                same_day = False
            if globus_category:
                same_day = bool(old and same_address and not restart_index
                                and state['globus_generation'] == old['state']['globus_generation'])
            ids=set(old.get('seen_ids',[])) if same_day else set()
            if pages_read:
                attempted={str(i) for i in processed if i not in (None,'','None')}
                ids.update(attempted)
                if 'unresolved_product_ids' in state:
                    failed={str(i) for i in state['unresolved_product_ids']} & attempted
                    for sku in attempted - failed:
                        if sku in unresolved and (unresolved[sku] or day) <= day:
                            del unresolved[sku]
                            reasons.pop(sku,None)
                    page_reasons = state.get('unresolved_reasons') or {}
                    for sku in failed:
                        if (unresolved.get(sku) or day) <= day:
                            unresolved[sku] = day
                            if sku in page_reasons:
                                reasons[sku] = page_reasons[sku]
                            else:
                                reasons.pop(sku,None)
            total=None if ozon_delivery else state.get('total_index_hits')
            remaining=max(0,total-following) if isinstance(total,int) and isinstance(following,int) else None
            if (magnolia_category or globus_category) and total is not None:
                remaining = max(0, total - len(ids))
            if following is None and not error and isinstance(total,int):
                remaining=0
            retry_after=stamp+CURSOR_FAILURE_COOLDOWN if error else 0
            if x5_pause:
                retry_after = max(retry_after,x5_pause)
            if state['source']=='krasnoe_beloe' and error=='rate_limited':
                retry_after=max(retry_after,state.get('kb_retry_after',0))
            if (state['source']=='magnolia' and error=='rate_limited'
                    or globus_category and error in {'rate_limited','network_blocked','http_forbidden','needs_login'}):
                publisher_retry = (state.get('read_failure') or {}).get('retry_after')
                if type(publisher_retry) in (float, int) and math.isfinite(publisher_retry):
                    retry_after = max(retry_after, publisher_retry)
                self._pause_source(db, state['source'], retry_after)
            row={'id':key,'source':state['source'],'state':{**state,'read_at':observed_at},'request':request.model_dump(),
                 'read_day':day,'seen_ids':sorted(ids),'unique_products_read':len(ids),
                 'unresolved_ids':sorted(unresolved),'unresolved_days':unresolved,'unresolved_reasons':reasons,'remaining_rows':remaining,
                 'pages_read':(old.get('pages_read',0) if same_day else 0)+pages_read,
                 'status':'paused' if error else 'pending' if following is not None else 'complete',
                 'last_error':error,'retry_after':retry_after,'last_attempt':stamp,
                 'full_assortment_verified':False}
            if state['source']=='pyaterochka':
                row['x5_detail_generation'] = x5_generation
                self._record_x5_details(db,key,x5_generation,x5_rows,ids)
            if state['source']=='dixy' and cursor_channel(state) in DIXY_STORE_CHANNELS:
                # Retain exact catalogue identifiers independently of the
                # changing order and the lifetime of the global index pass.
                proof = state if pages_read else {}
                anchors = dixy_retry_anchors(proof,unresolved,saved_dixy.get('dixy_retry_anchors',{}),observed_at)
                if anchors:
                    row['dixy_retry_anchors'] = anchors
                    row['dixy_saved_retry_times'] = {sku:when for sku,when in
                        saved_dixy.get('dixy_saved_retry_times',{}).items() if sku in anchors}
                    recheck = set(saved_dixy.get('dixy_retry_recheck',())) & anchors.keys()
                    if pages_read:
                        recheck -= set(processed)
                    if recheck:
                        row['dixy_retry_recheck'] = sorted(recheck)
                if saved_dixy.get('dixy_price_refresh_observations'):
                    row['dixy_price_refresh_observations'] = saved_dixy['dixy_price_refresh_observations']
                row['state'].pop('dixy_article_anchors',None)
                row['state'].pop('dixy_card_observations',None)
            if old_key and old_key!=key:
                db.execute('DELETE FROM cursors WHERE id=?',(old_key,))
            db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?,?)',(key,json.dumps(row,ensure_ascii=False),stamp))
            catalog_store=state.get('store')
            scope=state.get('scope')
            if not catalog_store and (address:=state.get('selected_address')):
                catalog_store={'id':'delivery:'+normalized_address(address),'address':address,'name':'Ozon Fresh · доставка'}
                scope='delivery_search'
            if state['source']=='krasnoe_beloe' and (pages_read or city_depth):
                result = observation[1] if observation else catalog_result
                depth = (kb_lookup_depths(state,row,processed,position,following,observed_at,pages_read,result)
                         if pages_read else {'pages_read':0,'branch_depths':[]})
                if city_depth is not None:
                    depth['branch_depths'].insert(0,city_depth)
                    depth['separate_scopes'] = True
                self._commit_batch(db,batch_id,stamp,depth=depth,offers=offers,observation=observation)
            elif catalog_store and state['source']=='amwine' and state.get('am_category') and (listing_batch or pages_read or restart_index):
                context = [state['am_internal_id'],state['am_category']]
                common = dict(source='amwine',store=catalog_store,channel=cursor_channel(state),query=state['query'],error=error)
                depths = []
                if listing_batch or restart_index:
                    event = listing_batch or dict(offset=0,next_offset=0,total=None,complete=False,ids=[],pages_read=0,observed_at=observed_at)
                    depths.append(dict(**common,**event,scope='published_product_category',
                        sku_categories={sku:[state['am_category']] for sku in event['ids']},
                        pass_context=json.dumps(context+['published_product_category'])))
                if pages_read or restart_index:
                    card_total = amwine_card_slots['reported_rows'] if amwine_card_slots is not None else None
                    depths.append(dict(**common,scope='category_then_branch_cards',ids=processed,offset=position,
                        next_offset=following,total=card_total,complete=row['status']=='complete',pages_read=pages_read,
                        observed_at=observed_at,sku_prices=branch_prices or {},sku_price_gaps=state.get('unresolved_reasons',{}),
                        sku_categories={sku:[state['am_category']] for sku in processed},sku_card_observations=branch_cards,
                        amwine_card_slots=amwine_card_slots,
                        amwine_unidentified_manifest_rows=sum(candidate['article'] is None for candidate in state['am_candidates'])
                        if amwine_card_slots is not None else None,
                        pass_context=json.dumps(context+['category_then_branch_cards'])))
                self._commit_batch(db,batch_id,stamp,depth={'branch_depths':depths,'separate_scopes':True},
                                   offers=offers,observation=observation)
            elif catalog_store and (pages_read or (restart_index and (magnolia_category or state['source'] in {'dixy','bristol','winelab','amwine','fixprice'}))):
                depth=dict(source=state['source'],store=catalog_store,channel=cursor_channel(state),
                    query=state['query'],ids=processed,offset=[0,0] if 'initial_processed_ids' in state else position,
                    next_offset=following,total=total,complete=row['status']=='complete',error=error,
                    pages_read=pages_read,observed_at=observed_at,scope=scope)
                if state['source'] == 'amwine':
                    depth.update(total=None,pass_context=state.get('am_internal_id'),sku_card_observations=branch_cards)
                if state['source'] in {'pyaterochka','winelab'} and branch_cards is not None:
                    depth['sku_card_observations'] = branch_cards
                if ozon_delivery:
                    depth['sku_card_observations'] = branch_cards
                if state['source'] == 'fixprice':
                    depth['pass_context'] = json.dumps(fixprice_cursor_scope(state))
                    if scope == FIXPRICE_CATEGORY_SCOPE:
                        if published_category.get('kind') == 'food_root':
                            menu_ids = {leaf['id'] for leaf in published_category.get('menu', {}).get('categories', [])}
                            memberships = {sku:[str(card['native_category_id'])] if card['native_category_id'] in menu_ids else []
                                           for sku,card in (branch_cards or {}).items()}
                        else:
                            memberships = {sku:[str(state['fp_category_id'])] for sku in processed}
                        depth.update(sku_categories=memberships, sku_card_observations=branch_cards,
                                     published_category=published_category)
                if bristol_category:
                    depth.update(pass_context=json.dumps(bristol_category),
                                 sku_categories={sku:[str(bristol_category[1])] for sku in processed},
                                 sku_card_observations=branch_cards,
                                 published_category=published_category)
                if magnolia_category:
                    from .magnolia_fields import category_anchors
                    depth.update(pass_context=magnolia_category[1],
                                 sku_categories={sku:[magnolia_category[1]] for sku in processed},
                                 published_category=published_category,
                                 variant_anchors=category_anchors(state.get('magnolia_category_boundary', []),
                                                                 state.get('magnolia_category_photo_urls')))
                    if refresh := state.get('magnolia_refresh'):
                        depth['magnolia_refresh'] = refresh
                if globus_category:
                    result = observation[1] if observation else catalog_result
                    variants = (result.browser_evidence.get('globus_variants') or {}) if result else {}
                    depth.update(pass_context=globus_category[2], published_category=published_category,
                                 sku_categories={sku:[str(globus_category[1])] for sku in processed},
                                 sku_card_observations=branch_cards,
                                 variant_anchors={sku:variants[sku] for sku in processed if sku in variants})
                if lenta_category is not None:
                    result = observation[1] if observation else catalog_result
                    variants = (result.browser_evidence.get('lenta_variant_anchors') or {}) if result else {}
                    depth.update(pass_context=str(lenta_category), published_category=published_category,
                                 variant_anchors={sku:variants[sku] for sku in processed if sku in variants})
                    if refresh := state.get('lenta_refresh'):
                        depth['lenta_refresh'] = refresh
                if pages_read and 'sku_categories' in state and 'sku_categories' not in depth:
                    depth['sku_categories'] = state['sku_categories']
                if branch_prices is not None:
                    depth['sku_prices'] = branch_prices
                    depth['sku_price_gaps'] = (dict.fromkeys(set(processed)-branch_prices.keys(),'price_evidence_missing')
                        if state['source']=='pyaterochka' or ozon_delivery else state['unresolved_reasons'])
                if (pages_read and state['source']=='dixy' and depth['channel'] in DIXY_STORE_CHANNELS
                        and 'unresolved_product_ids' in state):
                    result = observation[1] if observation else catalog_result
                    if result is not None and not result.cache_hit and result.source=='dixy':
                        verified = set(processed) - set(state['unresolved_product_ids'])
                        depth['sku_prices'] = dixy_price_evidence(state,result,verified)
                        cards = dixy_address_card_evidence(state,result,processed,observed_at)
                        if cards is not None:
                            depth['sku_card_observations'] = cards
                        failures = state.get('unresolved_reasons') or {}
                        depth['sku_price_gaps'] = {
                            sku:failures.get(sku) or 'price_evidence_missing'
                            for sku in set(processed) - depth['sku_prices'].keys()}
                self._commit_batch(db, batch_id, stamp, depth=depth, offers=offers, observation=observation)
            # Keep all unfinished work, including completed indexes whose exact prices need another check.
            db.execute("""
                DELETE FROM cursors WHERE id IN (
                    SELECT c.id FROM cursors c
                    WHERE json_extract(c.data, '$.status')='complete'
                      AND COALESCE(json_extract(c.data, '$.source'),'')!='globus'
                      AND NOT (json_extract(c.data, '$.source')='lenta'
                               AND COALESCE(json_extract(c.data, '$.state.scope'),'')='published_product_category')
                      AND COALESCE(json_array_length(c.data, '$.unresolved_ids'), 0)=0
                      AND NOT EXISTS (
                          SELECT 1 FROM magnolia_menus m
                          WHERE json_extract(c.data, '$.source')='magnolia'
                            AND m.store_id=json_extract(c.data, '$.state.store.id')
                            AND json_extract(m.data, '$.paths."' ||
                                json_extract(c.data, '$.state.magnolia_category.path') || '"') IS NOT NULL
                      )
                    ORDER BY updated DESC LIMIT -1 OFFSET 500
                )
            """)
        try:
            self.project_depth()
            if observation:
                self.project_observations()
        except (sqlite3.Error, OSError):
            # The committed page remains available to the maintenance process.
            pass
        return row

    def restart_globus_category(self, request, state):
        state = {**state,'globus_generation':uuid4().hex,'offset':0,'next_offset':0,'product_ids':[],
                 'seen_ids':[],'pages_read':0,'read_at':time.time(),'total_index_hits':None}
        for field in ('globus_head','globus_boundary','read_failure','stop_reason'):
            state.pop(field,None)
        return self.record(request,state,advance=True,pages_read=0,restart_index=True)['state']

    def restart_offset_index(self,request,state,total=None):
        state={**state,'offset':0,'next_offset':0,'product_ids':[],'seen_ids':[],
               'unresolved_product_ids':[],'sku_categories':{},
               'total_index_hits':total,'read_at':time.time(),'stop_reason':None}
        if state['source']=='pyaterochka':
            for field in ('processed_product_ids','x5_detail_anchors','x5_detail_observations','x5_stock_observations'):
                state.pop(field,None)
        if lenta_category_id(state) is not None:
            state.update(unresolved_reasons={},lenta_head_verified=False)
            state.pop('lenta_head',None)
            state.pop('lenta_boundary',None)
            if refresh := state.get('lenta_refresh'):
                state['lenta_refresh'] = refresh | {'generation':uuid4().hex}
        if state['source'] in {'bristol','winelab','amwine','fixprice'}:
            state.update(boundary_ids=[],unresolved_reasons={},pages_read=0)
            for key in ('initial_processed_ids','processed_product_ids'):
                state.pop(key,None)
            if bristol_cursor_scope(state):
                state.update(bristol_category_head=[],bristol_category_head_verified=False)
                state.pop('bristol_food_menu',None)
                state.pop('bristol_category_head_variants',None)
                state.pop('bristol_category_boundary_variants',None)
            elif state['source'] == 'winelab':
                state['winelab_next_page'] = 0
            elif state['source'] == 'amwine':
                state.update(am_candidates=None,am_manifest_day=None,total_index_hits=None)
                state.pop('am_card_slots',None)
                state.pop('am_article_resolution_failures',None)
                if state.get('am_category'):
                    state.update(am_listing_rows=[],am_listing_total=None,am_listing_next_page=1,am_listing_boundary=[])
                    state.pop('am_listing_batch',None)
            elif state['source'] == 'fixprice':
                state.update(fp_boundary=[],fp_seen=[],fp_next_page=1)
                state.pop('fp_menu',None)
                if state.get('fp_category_kind') == 'food_root':
                    state.update(fp_head=[],fp_head_verified=False)
        self.record(request,state,advance=True,pages_read=0,restart_index=True)
        return state

    def restart_paged_index(self, request, state):
        state = {**state, 'page': 1, 'next_page': 1, 'detail_offset': 0, 'next_detail_offset': 0,
                 'product_ids': [], 'processed_product_ids': [], 'seen_ids': [],
                 'read_at': time.time(), 'stop_reason': None}
        for key in ('initial_processed_ids', 'pages_read', 'magnolia_category_boundary', 'magnolia_category_photo_urls'):
            state.pop(key, None)
        if category := magnolia_cursor_scope(state):
            first_url = MAGNOLIA_BASE + category[1]
            state.update(page_url=first_url, next_url=first_url, total_index_hits=None, magnolia_native_category_id=None)
        self.record(request, state, advance=True, pages_read=0, restart_index=True)
        return state

    @staticmethod
    def _read_row(data,today):
        row = json.loads(data)
        if not perekrestok_candidate_scope(row['state']):
            row['state'].setdefault('read_at',row['last_attempt'])
        if row.get('read_day')!=today:
            row.update(seen_ids=[],unique_products_read=0,pages_read=0)
        days=unresolved_days(row)
        row['unresolved_ids']=sorted(days)
        row['unresolved_reasons']=unresolved_reasons(row, days)
        row['unresolved_products_from_prior_days']=sum(day != today for day in days.values())
        if (row.get('last_error')=='catalog_total_changed' and row['source']=='dixy'
                and cursor_channel(row['state']) in DIXY_STORE_CHANNELS):
            row['retry_after']=0
        return row

    def rows(self):
        clock=time.time()
        today=observation_day(clock)
        with closing(sqlite3.connect(self.path)) as db:
            pauses=dict(db.execute('SELECT source,retry_after FROM catalog_source_pauses WHERE retry_after>?',(clock,)))
            perekrestok_pauses=dict(db.execute('SELECT store_id,retry_after FROM perekrestok_branch_pauses WHERE retry_after>?',(clock,)))
            rows=[self._read_row(data,today) for data, in db.execute('SELECT data FROM cursors ORDER BY updated')]
        if any(row['source']==PEREKRESTOK for row in rows):
            from .perekrestok import perekrestok_access_retry_after
            pauses[PEREKRESTOK] = max(pauses.get(PEREKRESTOK,0),perekrestok_access_retry_after(self.path.parent))
        for row in rows:
            retry_after = pauses.get(row['source'],0)
            if row['source']==PEREKRESTOK:
                retry_after = max(retry_after,perekrestok_pauses.get((row['state'].get('store') or {}).get('id'),0))
            if retry_after:
                row['retry_after'] = max(row.get('retry_after', 0), retry_after)
        return rows

    def get(self,key):
        with closing(sqlite3.connect(self.path)) as db:
            row=db.execute('SELECT data FROM cursors WHERE id=?',(key,)).fetchone()
        if not row:raise ValueError('Продолжение не найдено')
        return self._read_row(row[0],observation_day(time.time()))

    def enqueue_dixy_price_refresh(self, branch):
        """Reuse a completed addressed pass for one previously verified variant."""
        from .deep_catalog import branch_matches
        from .dixy import article_code, dixy_article_anchor
        from .dixy_field_store import product_key
        from .market import canonical_text

        store = branch['store']
        quote = branch.get('last_price_example') or {}
        routes = {'dixy_web_store':('dixy_web_store','native_store_directory_and_product_address'),
                  'direct':('dixy_http_store','dixy_http_address_card')}
        route = routes.get(quote.get('sales_channel'))
        observed = card_observed_time(quote.get('observed_at'))
        identity = product_key(None,quote.get('id'),quote.get('name'),quote.get('url'))
        if (branch['source']!='dixy' or not route or quote.get('price_context_method')!=route[1]
                or quote.get('price_is_reference_only') is not False or quote.get('price_audience')=='personal'
                or not identity or observed is None or observed>time.time()):
            return None
        sku_code, product_id, title, _ = identity
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            records = db.execute('''SELECT data FROM cursors WHERE json_extract(data,'$.source')='dixy'
                AND json_extract(data,'$.status')='complete' AND json_extract(data,'$.state.store.id')=?
                ORDER BY updated DESC,id''',(store['id'],)).fetchall()
            target = None
            for raw, in records:
                row = json.loads(raw)
                cursor = row['state']
                if (cursor_channel(cursor)!=route[0] or cursor.get('scope')!='network_index_then_store_article_prices'
                        or not branch_matches(cursor.get('store'),store)):
                    continue
                matching = {sku for sku in row.get('seen_ids',()) if article_code(sku)==sku_code}
                if len(matching)!=1:
                    continue
                sku, = matching
                seen = row.get('dixy_price_refresh_observations',{}).get(sku)
                if seen and seen['product_id']==product_id and seen['observed_at']>=observed:
                    return row['id']
                if sku in unresolved_days(row):
                    saved = row.get('dixy_retry_anchors',{}).get(sku,{})
                    if (canonical_text(saved.get('name') or '')==title and saved.get('product_id')==product_id):
                        return row['id']
                    # Preserve a retry whose original variant has not been reconciled with this quote.
                    return None
                if target is None:
                    target = row, sku
            if target is None:
                return None
            row, sku = target
            anchor = dixy_article_anchor({'id':sku,'name':quote['name']})
            if anchor is None:
                return None
            days = unresolved_days(row)
            reasons = unresolved_reasons(row,days)
            days[sku] = observation_day(observed)
            reasons[sku] = 'price_expired'
            row.update(unresolved_days=days,unresolved_ids=sorted(days),unresolved_reasons=reasons)
            row.setdefault('dixy_retry_anchors',{})[sku] = {**anchor,'index_observed_at':quote['observed_at'],
                                                           'product_id':product_id}
            row.setdefault('dixy_price_refresh_observations',{})[sku] = {'observed_at':observed,'product_id':product_id}
            db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(row,ensure_ascii=False),row['id']))
            return row['id']

    def finish_price_retry(self, previous, retry, *, observation=None, started=None):
        key=previous['id']
        stamp=time.time()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT data FROM cursors WHERE id=?',(key,)).fetchone()
            row=json.loads(raw[0]) if raw else None
            if (not row or row['last_attempt']!=previous['last_attempt']
                    or row.get('price_retry')!=previous.get('price_retry')):
                return {'status':'price_retry_state_changed'}
            days=unresolved_days(row)
            attempted=set(retry['attempted_ids']) & days.keys()
            reported_failed = set(retry['unresolved_ids']) & attempted
            reported_confirmed = attempted - reported_failed
            depth = (dixy_retry_depth(row, observation[1], reported_confirmed, retry, attempted, started, stamp)
                     if observation else None)
            confirmed_articles = set(depth['sku_prices']) if depth else set()
            failed = attempted - confirmed_articles
            reasons=unresolved_reasons(row, days)
            page_reasons=retry.get('unresolved_reasons') or {}
            for sku in attempted:
                reasons.pop(sku,None)
            reasons.update({sku:page_reasons[sku] for sku in reported_failed if sku in page_reasons})
            reasons.update(dict.fromkeys(reported_confirmed - confirmed_articles, 'price_evidence_missing'))
            for sku in confirmed_articles:
                del days[sku]
            for sku in failed:
                days[sku]=observation_day(stamp)
            reason=retry['stop_reason']
            following=retry['next_offset']
            previous_retry = row.get('price_retry') or {}
            dry_sweeps = previous_retry.get('dry_sweeps', 0)
            confirmed = len(confirmed_articles)
            earlier_confirmations = previous_retry.get('confirmed_in_sweep', previous_retry.get('confirmed', 0)
                                                       if previous_retry.get('new_index_position') else 0)
            confirmed_in_sweep = earlier_confirmations + confirmed
            finished_sweep = following is None and reason is None
            summary={'status':'price_retry_paused' if reason else 'price_retry_finished',
                     'checked':len(attempted),'confirmed':confirmed,'remaining':len(days),
                     'new_index_position':following,'checked_at':stamp,'stop_reason':reason,
                     'retry_after':0}
            if depth and (cards := depth.get('sku_card_observations')):
                summary['addressed_cards'] = len(cards)
            if counts := Counter(reasons[sku] for sku in failed if sku in reasons):
                summary['reasons'] = dict(counts)
            if retry.get('read_failure'):
                summary['read_failure'] = retry['read_failure']
            kind = retry.get('retry_kind')
            if kind:
                summary['retry_kind'] = kind
            if kind == 'saved_articles':
                attempted_at = {sku:when for sku,when in row.get('dixy_saved_retry_times',{}).items() if sku in days}
                attempted_at.update(dict.fromkeys(failed,stamp))
                failed_article = (retry.get('read_failure') or {}).get('article_id')
                if (failed_article in days and failed_article in row.get('dixy_retry_anchors',{})
                        and reason in {'temporary','schema_changed','catalog_read_failed'}):
                    attempted_at[failed_article] = stamp
                row['dixy_saved_retry_times'] = attempted_at
                # Exact reads have no global position or sweep of their own.
                confirmed_in_sweep = earlier_confirmations
                if reason:
                    summary['retry_after'] = price_retry_backoff({**summary,'retry_after':stamp+900})
            elif finished_sweep:
                dry_sweeps = 0 if confirmed_in_sweep or not days else min(4, dry_sweeps + 1)
                if days:
                    delay = (min(DIXY_EMPTY_SWEEP_MAX_DELAY,DIXY_EMPTY_SWEEP_FIRST_DELAY * 2**(dry_sweeps-1))
                             if dry_sweeps else 900)
                    summary['retry_after'] = stamp + delay
                confirmed_in_sweep = 0
            elif reason:
                summary['retry_after']=price_retry_backoff({**summary,'retry_after':stamp+900})
            summary.update(dry_sweeps=dry_sweeps,confirmed_in_sweep=confirmed_in_sweep)
            if publisher_retry := dixy_publisher_retry_after(retry):
                summary['retry_after'] = max(summary['retry_after'],publisher_retry)
                self._pause_source(db,'dixy',summary['retry_after'])
            anchors = dixy_retry_anchors(retry,days,row.get('dixy_retry_anchors',{}),stamp,update_existing=False)
            if anchors:
                row['dixy_retry_anchors'] = anchors
                row['dixy_saved_retry_times'] = {sku:when for sku,when in
                    row.get('dixy_saved_retry_times',{}).items() if sku in anchors}
            else:
                row.pop('dixy_retry_anchors',None)
                row.pop('dixy_saved_retry_times',None)
            recheck = set(row.pop('dixy_retry_recheck',())) if not finished_sweep or kind == 'saved_articles' else set()
            recheck.update(sku for sku in failed if reasons.get(sku) == 'variant_mismatch')
            if recheck := recheck & anchors.keys():
                row['dixy_retry_recheck'] = sorted(recheck)
            else:
                row.pop('dixy_retry_recheck',None)
            row.update(unresolved_days=days,unresolved_ids=sorted(days),unresolved_reasons=reasons,price_retry=summary)
            # Keep the original cursor, pass day and page counters untouched.
            db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(row,ensure_ascii=False),key))
            if observation:
                # The event ledger gets only offers whose numeric proof went into this batch.
                offers = [offer for offer in observation[1].offers
                          if dixy_price_article(row['state'], offer) in confirmed_articles]
                self._commit_batch(db, f'retry:{key}:{stamp}', stamp, depth=depth, offers=offers, observation=observation)
        if depth:
            try:
                self.project_depth()
            except (sqlite3.Error,OSError):
                # The confirmed retry remains in the same journal as its price batch.
                pass
        return summary

    def finish_price_evidence_repair(self, previous, retry, missing, *, observation=None, started=None):
        key = previous['id']
        stamp = time.time()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            raw = db.execute('SELECT data FROM cursors WHERE id=?',(key,)).fetchone()
            row = json.loads(raw[0]) if raw else None
            if (not row or row['last_attempt']!=previous['last_attempt'] or
                row.get('price_evidence_repair')!=previous.get('price_evidence_repair')):
                return {'status':'price_retry_state_changed'}
            attempted = set(retry['attempted_ids']) & missing
            confirmed = attempted - set(retry['unresolved_ids'])
            depth = (dixy_retry_depth(row, observation[1], confirmed, retry, attempted, started, stamp)
                     if observation else None)
            repaired = len(depth['sku_prices']) if depth else 0
            reason = retry['stop_reason']
            following = retry['next_offset']
            remaining = len(missing)-repaired
            # Keep source failures on cooldown. A local budget stop can resume
            # the same window and will skip the prices already saved.
            failed_read = reason not in (None,'request_budget','time_limit')
            retry_after = stamp+CURSOR_FAILURE_COOLDOWN if remaining and (following is None or failed_read) else 0
            if publisher_retry := dixy_publisher_retry_after(retry):
                retry_after = max(retry_after,publisher_retry)
                self._pause_source(db,'dixy',retry_after)
            summary = dict(status='price_repair_paused' if reason else 'price_repair_finished',
                           checked=len(attempted),confirmed=repaired,remaining=remaining,new_index_position=following,
                           checked_at=stamp,stop_reason=reason,retry_after=retry_after)
            if depth and (cards := depth.get('sku_card_observations')):
                summary['addressed_cards'] = len(cards)
            for field in ('reasons','read_failure'):
                if field in retry:
                    summary[field] = retry[field]
            row['price_evidence_repair'] = summary
            db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(row,ensure_ascii=False),key))
            if depth:
                # Recovery adds numeric evidence and history without generating offer events.
                self._commit_batch(db,f'price-repair:{key}:{stamp}',stamp,depth=depth,observation=observation)
        if depth:
            try:
                self.project_depth()
            except (sqlite3.Error,OSError):
                # The repair checkpoint and outbox batch committed together.
                pass
        return summary

    def next(self,wanted=(),state=None):
        clock=time.time()
        rows=[r for r in self.rows() if (due:=scheduled_at(r,state or {})) is not None and due<=clock]
        # Oldest attempted source first, then its oldest cursor.
        from .catalog_progress import queue_priority
        return max(rows,key=lambda r:(not magnolia_refresh_work(r),queue_priority(r,wanted)),default=None)
