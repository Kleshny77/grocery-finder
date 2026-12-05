"""Reviewed photos of exact Globus packages, separate from the retailer's numeric fields."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from .globus_label_store import verified_detail_identity
from .globus_nutrition import ENERGY_FIELDS, validated_nutrition
from .models import Nutrition
from .normalize import amount_from_name
from .product_links import globus_product_path
from .product_media import MAX_PHOTO_BYTES, _decoded_photo, package_matches, verified_photo
from .ranking import normalized_address


SCOPE = 'globus_package_photo_label'
PROJECTION = 'globus_package_label_projection'
MAX_AGE = 24 * 3600
NUTRIENTS = tuple(ENERGY_FIELDS.values())


def package_evidence(detail, anchor, store, observed):
    from .catalog_progress import card_observed_time

    proof = detail.get('package_label')
    if not isinstance(proof, dict):
        return None
    address = normalized_address(store.get('address'))
    if (not address or proof.get('store_address') != address or proof.get('store_id') != store.get('id')
            or store['id'] != detail.get('selected_store_id')
            or any(proof.get(key) != anchor.get(key) or anchor.get(key) != detail.get(key)
                   for key in ('sku', 'name', 'product_path'))):
        return None
    try:
        if not verified_detail_identity(detail, datetime.fromtimestamp(observed, timezone.utc)):
            return None
        values = proof.get('nutrition')
        if not isinstance(values, dict) or any(type(values.get(key)) not in (int, float) for key in NUTRIENTS):
            return None
        validated_nutrition(values)
    except (KeyError, TypeError, ValueError):
        return None
    barcode = proof.get('barcode')
    if (not isinstance(barcode, str) or not re.fullmatch(r'(?:[0-9]{8}|[0-9]{12,14})', barcode)
            or sum(int(digit) * (1 if index % 2 == 0 else 3)
                   for index, digit in enumerate(reversed(barcode))) % 10
            or proof.get('retailer_barcodes') != [barcode]):
        return None
    mass = proof.get('package_g')
    if type(mass) not in (int, float) or (mass, 'g') != amount_from_name(anchor['name']):
        return None
    photo = verified_photo('globus', proof.get('photo'))
    images = proof.get('retailer_images')
    preview = anchor.get('photo_url')
    if (not photo or not preview or proof.get('listing_preview_url') != preview
            or not isinstance(images, list) or photo['url'] not in images or preview not in images):
        return None
    pdp_at = card_observed_time(proof.get('pdp_observed_at'))
    photo_at = card_observed_time(photo['checked_at'])
    if pdp_at is None or photo_at is None or not observed - MAX_AGE <= pdp_at <= photo_at <= observed:
        return None
    return proof


def effective_package_nutrition(detail, proof):
    native = detail.get('nutrition')
    if proof is None:
        return native
    try:
        native_label = validated_nutrition(native) if native else None
        pictured = validated_nutrition(proof['nutrition'])
    except (KeyError, TypeError, ValueError):
        return None
    if native_label and (native_label.basis != pictured.basis or any(
            key in native_label.ranges
            or (value := getattr(native_label, key)) is not None and value != getattr(pictured, key)
            for key in NUTRIENTS)):
        return None
    return proof['nutrition']


def consensus(entries, detail):
    if not entries:
        return None, detail.get('nutrition')
    proof, agreed = entries[0]
    nutrition = effective_package_nutrition(detail, proof)
    if (not agreed or not nutrition or any(
            other['barcode'] != proof['barcode'] or values != agreed for other, values in entries)):
        return proof, None
    return proof, nutrition


def resolved_package_label(detail, anchor, store, observed):
    candidates = []
    for candidate in (detail.get('package_label'), *detail.get('package_label_alternatives', ())):
        if not (proof := package_evidence(detail | {'package_label': candidate}, anchor, store, observed)):
            continue
        agreed = effective_package_nutrition(detail, proof)
        if proof.get('retailer_nutrition') and not effective_package_nutrition(
                {'nutrition': proof['retailer_nutrition']}, proof):
            agreed = None
        candidates.append((proof, agreed))
    return consensus(candidates, detail)


def package_key(anchor, store):
    return (anchor['sku'], anchor['name'].casefold(), anchor['product_path'], anchor.get('photo_url'),
            store['id'], normalized_address(store['address']))


def publish_package_label(runtime, queue_id, report, image, *, additional_queues=()):
    """Attach an operator's reading of the original checked image to current branch passes."""
    from .catalog_progress import CatalogProgress
    from .catalog_queue import CatalogQueue
    from .continuation import same_branch
    from .globus_fields import field_anchors
    from .models import Store

    queue = CatalogQueue(runtime)
    progress = CatalogProgress(runtime)
    target = progress.saved_globus_category(queue.get(queue_id)['state'])
    if (not target or not target['complete'] or report.get('source') != 'globus'
            or report.get('store_context_rechecked') is not True
            or report.get('store_id') != target['store']['id']
            or report.get('category_id') != target['published_category']['id']
            or report.get('generation') != target['published_category']['generation']):
        raise ValueError('globus_package_context_unverified')
    review = report['reviewed_package_label']
    sku = review['sku']
    anchor = field_anchors(target).get(sku)
    exact = report['details'].get(sku, {})
    if (not anchor or sku not in target['sku_fields'] or exact.get('returned_sku') != sku
            or exact.get('returned_name') != anchor['name'] or exact.get('returned_product_path') != anchor['product_path']
            or exact.get('status') not in ('observed', 'label_missing') or review.get('product_name') != anchor['name']):
        raise ValueError('globus_package_variant_unverified')
    photo = review.get('photo') or {}
    with Path(image).open('rb') as original:
        content = original.read(MAX_PHOTO_BYTES + 1)
    if (not verified_photo('globus', photo) or len(content) > MAX_PHOTO_BYTES
            or hashlib.sha256(content).hexdigest() != photo['sha256']
            or not _decoded_photo(content, photo['mime'])):
        raise ValueError('globus_package_image_unverified')
    store = target['store']
    proof = {
        **{key: anchor[key] for key in ('sku', 'name', 'product_path')},
        'store_id': store['id'], 'store_address': normalized_address(store['address']),
        'barcode': review['gtin'], 'retailer_barcodes': exact['retailer_barcodes'],
        'retailer_images': exact['media_urls']['images'], 'pdp_observed_at': exact['observed_at'],
        'listing_preview_url': anchor['photo_url'],
        'photo': photo, 'package_g': review['package_g'], 'nutrition': review['nutrition'],
        'retailer_nutrition': exact.get('nutrition'),
    }
    prepared = []
    observed = time.time()
    other_ids = dict.fromkeys(key for key in additional_queues if key != queue_id)
    other_passes = [progress.saved_globus_category(queue.get(key)['state']) for key in other_ids]
    for current in [target, *other_passes]:
        current_anchor = field_anchors(current).get(sku) if current else None
        if (not current or not current['complete'] or not current_anchor or sku not in current['sku_fields']
                or not same_branch(Store.model_validate(current['store']), Store.model_validate(store))):
            raise ValueError('globus_package_context_unverified')
        entry = current['sku_fields'][sku]
        detail = entry['detail']
        existing = package_evidence(detail, current_anchor, current['store'], observed)
        updated = detail | {'package_label': proof}
        if not package_evidence(updated, current_anchor, current['store'], observed):
            raise ValueError('globus_package_variant_unverified')
        if existing and (existing['barcode'] != proof['barcode'] or existing['nutrition'] != proof['nutrition']):
            alternatives = detail.get('package_label_alternatives', [])
            if proof not in alternatives:
                updated = detail | {'package_label_alternatives': [*alternatives, proof]}
            else:
                continue
        if updated != detail:
            prepared.append((current, entry | {'detail': updated}))
    return sum(progress.record_globus_fields(current, {sku: entry}) for current, entry in prepared)


def _identity(offer):
    from .globus_gallery import remove_projection
    from .product_media import saved_photo

    if (offer.source != 'globus' or offer.sales_channel != 'direct' or not offer.store_context_verified
            or offer.fulfillment != 'pickup' or not offer.store):
        return None
    sku = offer.catalog_product_id or offer.id
    if package_matches(offer, sku, offer.name) and (photo := saved_photo(remove_projection(offer))):
        return package_key({'sku': sku, 'name': offer.name, 'product_path': globus_product_path(offer.url),
                            'photo_url': photo['images'][0]}, offer.store.model_dump())
    return None


def _restore(offer):
    original = offer.metrics.get(PROJECTION)
    if not original:
        return offer
    metrics = {key: value for key, value in offer.metrics.items()
               if key not in (PROJECTION, 'nutrition_observation', 'nutrition_evidence')}
    for key in ('nutrition_observation', 'nutrition_evidence'):
        if key in original:
            metrics[key] = original[key]
    return offer.model_copy(update={'nutrition': Nutrition.model_validate(original['nutrition']), 'metrics': metrics})


def _project(offer, entries):
    if not entries:
        return offer
    native = offer.nutrition.model_dump(exclude_none=True)
    has_native = any(key in native or key in native.get('ranges', {}) for key in NUTRIENTS)
    proof, nutrition = consensus(entries, {'nutrition': native if has_native else None})
    if offer.gtin and offer.gtin_verified and offer.gtin.zfill(14) != proof['barcode'].zfill(14):
        return offer
    old_metrics = offer.metrics
    original = {'nutrition': native}
    for key in ('nutrition_observation', 'nutrition_evidence'):
        if key in old_metrics:
            original[key] = old_metrics[key]
    metrics = old_metrics | {PROJECTION: original}
    if nutrition is None:
        metrics.pop('nutrition_observation', None)
        metrics['nutrition_evidence'] = {'state': 'conflicting', 'source_url': proof['photo']['url']}
        return offer.model_copy(update={'nutrition': Nutrition(), 'metrics': metrics})
    metrics.pop('nutrition_evidence', None)
    metrics['nutrition_observation'] = {'scope': SCOPE, 'source_url': proof['photo']['url'],
        'photo_sha256': proof['photo']['sha256'], 'gtin': proof['barcode'],
        'observed_at': proof['photo']['checked_at'], 'cache_hit': True}
    return offer.model_copy(update={'nutrition': validated_nutrition(nutrition), 'metrics': metrics})


def read_package_labels(runtime, skus=None):
    path = Path(runtime) / 'catalog-progress.sqlite3'
    if (skus is not None and not skus) or not path.is_file():
        return {}
    matches = {}
    observed = time.time()
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.1)) as db:
            rows = db.execute('''SELECT f.data,json_extract(p.data,'$.store') FROM globus_field_observations f
                JOIN passes p ON f.pass_key=p.key
                  AND f.generation=json_extract(p.data,'$.published_category.generation')
                WHERE (?1 IS NULL OR f.sku IN (SELECT value FROM json_each(?1)))
                  AND json_extract(p.data,'$.source')='globus' AND json_extract(p.data,'$.channel')='direct'
                  AND json_extract(f.data,'$.detail.package_label') IS NOT NULL
                ORDER BY julianday(json_extract(f.data,'$.detail.package_label.photo.checked_at')) DESC''',
                (json.dumps(list(skus)) if skus is not None else None,))
            for raw, store_data in rows:
                entry, store = json.loads(raw), json.loads(store_data)
                anchor = entry['variant_anchor']
                proof, nutrition = resolved_package_label(entry['detail'], anchor, store, observed)
                if proof:
                    matches.setdefault(package_key(anchor, store), []).append((proof, nutrition))
    except (OSError, sqlite3.Error):
        return {}
    return matches


def apply_package_labels(runtime, offers):
    offers = [_restore(offer) for offer in offers]
    identities = [_identity(offer) for offer in offers]
    matches = read_package_labels(runtime, {key[0] for key in identities if key})
    return [_project(offer, matches.get(identity)) for offer, identity in zip(offers, identities, strict=True)]



def main():
    import argparse

    parser = argparse.ArgumentParser(description='Register a reviewed package photo in an isolated Globus catalog.')
    parser.add_argument('runtime', type=Path)
    parser.add_argument('queue_id')
    parser.add_argument('report', type=Path)
    parser.add_argument('image', type=Path)
    parser.add_argument('--additional-queue', action='append', default=[])
    args = parser.parse_args()
    count = publish_package_label(args.runtime, args.queue_id, json.loads(args.report.read_text()),
                                  args.image, additional_queues=args.additional_queue)
    print(json.dumps({'updated_category_passes': count}))


if __name__ == '__main__':
    main()
