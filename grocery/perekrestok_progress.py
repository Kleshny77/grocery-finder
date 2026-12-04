"""Import addressed category windows into the catalog progress ledger."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time
from urllib.parse import urlsplit

from .catalog_fields import catalog_field_coverage
from .catalog_progress import CatalogProgress, card_observed_time
from .models import Store
from .perekrestok_catalog import CATEGORY_PAGE_SIZE, category_label_queue


SOURCE = 'perekrestok'
SCOPE = 'selected_store_category_feed'
STOCK_EVIDENCE = 'perekrestok_retail_feed_balance_state'


def category_windows(report, queue, read_at):
    if (report.get('request_filter') != {'category':queue['category_id']}
            or report.get('read_method') != 'native_browser'
            or report.get('checked_boundary_page') is not None or report.get('prior_sku_ids', [])
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',queue['sap_id'])):
        raise ValueError('category_progress_context_unverified')
    windows = []
    previous_stamp = 0
    has_next = True
    for number,page in enumerate(report['pages'],1):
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
              'amount','amount_unit','observed_at','quantity_promotion'}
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


def import_category_pass(runtime, report, store_id):
    queue = category_label_queue(report,store_id)
    windows, has_next = category_windows(report,queue,time.time())
    memberships, prices, cards, variants = category_items(report,queue)
    category, sap = queue['category_id'], queue['sap_id']
    category_info = {
        'category_id':category, 'title':f'Раздел №{category}', 'selected_sap_id':sap,
        'request_filter':{'category':category}, 'page_size':CATEGORY_PAGE_SIZE, 'windows':windows,
        'read_started_at':windows[0]['observed_at'], 'source_url':report['source_url'],
        'seed_fingerprint':queue['seed_fingerprint'],
    }
    fingerprint = hashlib.sha256(json.dumps([category_info,memberships,prices,cards,variants],sort_keys=True).encode()).hexdigest()
    category_info['report_fingerprint'] = fingerprint
    store = Store.model_validate(report['selected_store']).model_dump(include={'id','name','address','latitude','longitude'})
    written = CatalogProgress(runtime).record(SOURCE,store,'direct','',queue['observed_skus'],
        scope=SCOPE,pass_context=[SCOPE,sap,category],batch_id='perekrestok-category:'+fingerprint,
        observed_at=card_observed_time(windows[-1]['observed_at']),pages_read=len(windows),complete=not has_next,
        next_offset=len(windows)*CATEGORY_PAGE_SIZE if has_next else None,
        published_category=category_info,sku_categories=memberships,sku_prices=prices,
        sku_card_observations=cards,variant_anchors=variants)
    return {'source':SOURCE,'store_id':queue['store_id'],'category_id':category,'pages_read':written['pages'],
            'read_skus':len(written['ids']),'end_of_feed_reported':written['end_reached'],
            'full_assortment_verified':False}


def category_field_coverage(runtime, rows, read_at):
    from .deep_catalog import kbju_complete
    from .perekrestok_labels import PerekrestokLabels, branch_key, exact_identity, verified_label
    from .perekrestok_photos import PerekrestokPhotos

    identities = {
        row['key']:{sku:key for sku,variant in row.get('variant_anchors',{}).items()
                    if (key := exact_identity(sku,variant.get('name')))}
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
            saved = verified_label(labels,key,branch,as_of)
            if saved and kbju_complete(saved[0].model_dump(exclude_none=True)):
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
