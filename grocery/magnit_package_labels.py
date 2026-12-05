"""Use reviewed package labels only for the same Magnit branch and variant."""

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .catalog_category_fields import exact_detail_url, listing_variant, nutrition_agrees
from .deep_catalog import (CatalogSnapshots, NUTRITION_FIELDS, branch_matches, kbju_complete,
                           manufacturer_unspecified, pictured_package_evidence, snapshot_nutrition_evidence)
from .magnit_scan import PHOTO_GALLERY_MAX_AGE_SECONDS
from .models import Nutrition
from .normalize import clean
from .offer_state import fresh_observation
from .product_media import saved_photo


SCOPE = 'magnit_package_photo_label'
PROJECTION = 'magnit_package_label_projection'
NUTRITION_METRICS = ('nutrition_observation', 'nutrition_evidence')


def _restore(offer):
    original = offer.metrics.get(PROJECTION)
    if original is None:
        return offer
    metrics = {key: value for key, value in offer.metrics.items()
               if key not in (*NUTRITION_METRICS, PROJECTION)}
    metrics.update(original['metrics'])
    return offer.model_copy(update={'nutrition': Nutrition.model_validate(original['nutrition']), 'metrics': metrics})


def _identity(offer, clock):
    if (offer.source != 'magnit' or offer.sales_channel != 'magnit_in_store'
            or not offer.store_context_verified or not offer.store or offer.fulfillment != 'pickup'
            or offer.price_basis != 'package' or not offer.amount or offer.metrics.get('manufacturer_varies')):
        return None
    sku = offer.catalog_product_id or offer.id
    if sku != offer.id or not sku.isascii() or not sku.isdecimal():
        return None
    photo = saved_photo(offer)
    if (photo is None or photo['observed_at'] != offer.observed_at or not fresh_observation(
            photo['observed_at'], max_age=PHOTO_GALLERY_MAX_AGE_SECONDS, as_of=clock)):
        return None
    return (sku, clean(offer.name).casefold(), (offer.amount, offer.amount_unit)), photo


def _snapshot_labels(snapshots, requested):
    matches = defaultdict(list)
    with closing(snapshots.connect()) as db:
        snapshots_and_skus = db.execute("""
            SELECT DISTINCT labels.snapshot_id, labels.sku, snapshots.context
            FROM deep_package_labels labels JOIN deep_snapshots snapshots ON snapshots.id=labels.snapshot_id
            WHERE labels.sku IN (SELECT value FROM json_each(?))
              AND json_extract(snapshots.context,'$.source')='magnit'
              AND json_extract(snapshots.context,'$.channel')='magnit_in_store'
        """, (json.dumps(list(requested)),)).fetchall()
    for ident, sku, context in snapshots_and_skus:
        store = json.loads(context)['store']
        if not any(branch_matches(store, offer.store.model_dump()) for offer in requested[sku]):
            continue
        listing = snapshots.latest_listing(ident, sku)
        detail = snapshots.details(ident, sku).get(sku, {})
        if listing and exact_detail_url(detail.get('source_url'), store['id'], sku):
            page, row = listing
            conflicts = snapshots.photo_variant_conflicts({sku: row})
            labels = snapshots.package_labels(ident, sku, variant_conflicts=conflicts).get(sku, {})
            matches[sku].append((store, page, row, detail, labels))
    return matches


def _label_for_offer(offer, identity, photo, snapshots, clock):
    matches = []
    proof = photo.get('verification') or {}
    for store, page, row, detail, labels in snapshots:
        if not branch_matches(store, offer.store.model_dump()) or listing_variant(row) != identity:
            continue
        if manufacturer_unspecified(row, detail):
            return None
        current = {digest: label for digest, label in labels.items()
                   if label['photo']['url'] in photo['images']
                   and (proof.get('url') != label['photo']['url'] or proof['sha256'] == digest)
                   and fresh_observation(label['photo']['checked_at'], max_age=PHOTO_GALLERY_MAX_AGE_SECONDS,
                                         as_of=clock)}
        package = pictured_package_evidence('magnit', row, detail, current)
        if not package:
            continue
        if snapshot_nutrition_evidence(row, page, detail, package, {})['state'] == 'conflicting':
            return None
        if label := package.get('pictured_package_nutrition'):
            matches.append(label)
    if not matches:
        return None
    latest = max(matches, key=lambda label: label['photo']['checked_at'])
    barcode = latest['gtin'].zfill(14)
    if (offer.gtin_verified and offer.gtin and offer.gtin.zfill(14) != barcode
            or any(label['gtin'].zfill(14) != barcode or label['nutrition'] != latest['nutrition'] for label in matches)):
        return None
    return latest


def _project(offer, label):
    values = label['nutrition']
    native = offer.nutrition
    if (kbju_complete(native.model_dump()) or native.mass_scope == 'edible'
            or any(field in native.ranges for field in NUTRITION_FIELDS)
            or not nutrition_agrees(values, native.model_dump())
            or (offer.metrics.get('nutrition_evidence') or {}).get('state') == 'conflicting'):
        return offer
    basis_matches = native.basis == values['basis']
    nutrition = Nutrition.model_validate(values | {'fiber': native.fiber if basis_matches else None,
        'ranges': native.ranges if basis_matches else {}, 'mass_scope': native.mass_scope})
    photo = label['photo']
    previous = {key: offer.metrics[key] for key in NUTRITION_METRICS if key in offer.metrics}
    metrics = {key: value for key, value in offer.metrics.items() if key not in NUTRITION_METRICS}
    metrics[PROJECTION] = {'nutrition': native.model_dump(), 'metrics': previous}
    metrics['nutrition_observation'] = {'scope': SCOPE, 'source_url': photo['url'],
        'photo_sha256': photo['sha256'], 'gtin': label['gtin'], 'observed_at': photo['checked_at'], 'cache_hit': True}
    return offer.model_copy(update={'nutrition': nutrition, 'metrics': metrics})


def apply_package_labels(runtime, offers):
    offers = [_restore(offer) for offer in offers]
    path = Path(runtime) / 'catalog-progress.sqlite3'
    if not path.is_file():
        return offers
    clock = datetime.now(timezone.utc)
    identities = [_identity(offer, clock) for offer in offers]
    requested = defaultdict(list)
    for offer, identity in zip(offers, identities, strict=True):
        if identity:
            requested[identity[0][0]].append(offer)
    if not requested:
        return offers
    try:
        matches = _snapshot_labels(CatalogSnapshots(path, read_only=True), requested)
    except (OSError, sqlite3.Error):
        return offers
    result = []
    for offer, match in zip(offers, identities, strict=True):
        label = None
        if match:
            identity, photo = match
            label = _label_for_offer(offer, identity, photo, matches[identity[0]], clock)
        result.append(_project(offer, label) if label else offer)
    return result
