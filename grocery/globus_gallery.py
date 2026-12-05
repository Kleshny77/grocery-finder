"""Publish a variant-specific Globus gallery image without altering the listing anchor."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time

from .catalog_progress import CatalogProgress, card_observed_time
from .normalize import clean
from .product_links import globus_product_path
from .product_media import package_matches, photo_binding, saved_photo, verified_photo
from .ranking import normalized_address


PROJECTION_KEY = 'globus_gallery_photo'


def pictured_units(name):
    match = re.search(r'\b([1-9][0-9]*)\s*[×xх]\s*[1-9][0-9]', name.casefold())
    if match is None:
        match = re.search(r'\b([1-9][0-9]*)\s*шт(?:ук[аи]?)?\b',name.casefold())
    return int(match[1]) if match else None


def gallery_photo(photo, anchor, store):
    proof = verified_photo('globus',photo)
    gallery = photo.get('gallery') or {}
    if (not proof or gallery.get('sku') != anchor['sku'] or gallery.get('name') != anchor['name']
            or gallery.get('product_path') != anchor['product_path']
            or gallery.get('store_id') != store['id']
            or gallery.get('store_address') != normalized_address(store['address'])
            or type(gallery.get('pictured_units')) is not int
            or gallery['pictured_units'] != pictured_units(anchor['name'])):
        return None
    opened = card_observed_time(gallery.get('pdp_observed_at'))
    checked = card_observed_time(proof['checked_at'])
    return proof if opened is not None and checked is not None and opened <= checked <= time.time() else None


def publish_gallery_photo(runtime, queue_id, sku, report):
    from .catalog_queue import CatalogQueue
    from .continuation import same_branch
    from .globus_fields import field_anchors
    from .models import Store

    queue = CatalogQueue(runtime)
    state = queue.get(queue_id)['state']
    progress = CatalogProgress(runtime)
    target = progress.saved_globus_category(state)
    if (not target or not target['complete'] or report.get('source') != 'globus'
            or report.get('store_context_rechecked') is not True
            or report.get('generation') != target['published_category']['generation']
            or report.get('category_id') != target['published_category']['id']
            or report.get('store_id') != target['store']['id']):
        raise ValueError('globus_gallery_context_unverified')
    proof_store = Store.model_validate(report.get('verified_store'))
    if not same_branch(proof_store,Store.model_validate(target['store'])):
        raise ValueError('globus_gallery_context_unverified')

    anchors = field_anchors(target)
    anchor = anchors.get(sku)
    entries = target['sku_fields']
    entry = entries.get(sku)
    if not anchor or not entry:
        raise ValueError('globus_gallery_variant_unverified')
    checked = (report.get('asset_checks') or {}).get(sku) or {}
    details = report.get('details') or {}
    detail = details.get(sku) or {}
    proof = verified_photo('globus',checked)
    if not proof or checked.get('pack_size_visible_verified') is not True:
        raise ValueError('globus_gallery_variant_unverified')

    def same_variant(article, item):
        return (article.get('status') in ('observed','label_missing')
                and article.get('returned_sku') == item['sku']
                and article.get('returned_product_path') == item['product_path']
                and clean(article.get('returned_name')).casefold() == item['name'].casefold())

    def gallery_urls(article):
        return {url for urls in article.get('media_urls',{}).values() for url in urls}

    shared = {other for other,item in anchors.items() if item['photo_url'] == anchor['photo_url']}
    url = proof['url']
    if len(shared) < 2 or any(not same_variant(details.get(key,{}),anchors[key])
                              or anchor['photo_url'] not in gallery_urls(details.get(key,{})) for key in shared):
        raise ValueError('globus_gallery_variant_unverified')
    if (url not in gallery_urls(detail)
            or any(url in gallery_urls(other) for other_sku,other in details.items() if other_sku != sku)
            or any(url == item['photo_url'] for item in anchors.values())
            or any(other['photo'].get('sha256') == proof['sha256'] for key,other in entries.items() if key != sku)):
        raise ValueError('globus_gallery_image_shared')

    photo = {'state':'working', **proof, 'gallery': {
        'sku':sku,'name':anchor['name'],'product_path':anchor['product_path'],
        'store_id':target['store']['id'],'store_address':normalized_address(target['store']['address']),
        'pdp_observed_at':detail.get('observed_at'),'pictured_units':checked.get('pictured_units'),
    }}
    if not gallery_photo(photo,anchor,target['store']):
        raise ValueError('globus_gallery_photo_unverified')
    return progress.record_globus_fields(target,{sku:dict(entry,photo=photo)})


def conflicting_photo(db, sku, store_id, photo):
    return db.execute('''SELECT 1 FROM globus_field_observations f
        JOIN passes p ON f.pass_key=p.key
          AND f.generation=json_extract(p.data,'$.published_category.generation')
        WHERE f.sku<>? AND json_extract(p.data,'$.store.id')=?
          AND json_extract(p.data,'$.source')='globus' AND json_extract(p.data,'$.channel')='direct'
          AND json_extract(f.data,'$.photo.state')='working'
          AND (json_extract(f.data,'$.photo.url')=? OR json_extract(f.data,'$.photo.sha256')=?)
        LIMIT 1''',(sku,store_id,photo['url'],photo['sha256'])).fetchone() is not None


def remove_projection(offer):
    if PROJECTION_KEY not in offer.metrics:
        return offer
    metrics = dict(offer.metrics)
    original = metrics.pop(PROJECTION_KEY)
    metrics.pop('product_photo',None)
    if original:
        metrics['product_photo'] = original
    return offer.model_copy(update={'metrics':metrics})


def apply_gallery_photos(runtime, offers):
    from .globus_fields import SHARED_FIELD_MAX_AGE

    offers = [remove_projection(offer) for offer in offers]

    def identity(offer):
        if (offer.source != 'globus' or offer.sales_channel != 'direct' or not offer.store_context_verified
                or offer.fulfillment != 'pickup' or not offer.store):
            return None
        return (offer.catalog_product_id or offer.id, offer.name.casefold(), globus_product_path(offer.url),
                offer.store.id, normalized_address(offer.store.address))

    identities = [identity(offer) for offer in offers]
    skus = sorted({key[0] for key in identities if key})
    path = Path(runtime)/'catalog-progress.sqlite3'
    if not skus or not path.is_file():
        return offers
    matches = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.1)) as db:
            rows = db.execute('''SELECT f.data,json_extract(p.data,'$.store') FROM globus_field_observations f
                JOIN passes p ON f.pass_key=p.key
                  AND f.generation=json_extract(p.data,'$.published_category.generation')
                WHERE f.sku IN (SELECT value FROM json_each(?))
                  AND json_extract(p.data,'$.source')='globus' AND json_extract(p.data,'$.channel')='direct'
                  AND json_extract(f.data,'$.photo.gallery') IS NOT NULL''',(json.dumps(skus),))
            for raw, store_data in rows:
                entry, store = json.loads(raw), json.loads(store_data)
                anchor = entry['variant_anchor']
                proof = gallery_photo(entry['photo'],anchor,store)
                if proof and not conflicting_photo(db,anchor['sku'],store['id'],proof):
                    key = (anchor['sku'],anchor['name'].casefold(),anchor['product_path'],
                           store['id'],normalized_address(store['address']))
                    checked = card_observed_time(proof['checked_at'])
                    if checked is not None and (key not in matches or checked > matches[key][0]):
                        matches[key] = checked, anchor['name'], proof
    except (OSError, sqlite3.Error):
        return offers

    updated = []
    for offer, key in zip(offers,identities,strict=True):
        if key in matches:
            checked, title, proof = matches[key]
            if 0 <= time.time()-checked <= SHARED_FIELD_MAX_AGE and package_matches(offer,key[0],title):
                if binding := photo_binding(offer,key[0],title,[proof['url']],proof['checked_at']):
                    offer = offer.model_copy(update={'metrics':offer.metrics | {
                        PROJECTION_KEY:saved_photo(offer),
                        'product_photo':binding | {'verification':proof}}})
        updated.append(offer)
    return updated
