"""Reuse exact product fields between published listing snapshots of one branch."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import re
import sqlite3

from .catalog_category_fields import listing_signature, product_evidence, valid_time
from .deep_catalog import CATEGORY_SCOPE, branch_matches
from .product_media import verified_photo


MAX_AGE = timedelta(hours=24)
ASSET = re.compile(
    r'https://images-foodtech\.magnit\.ru/[A-Za-z0-9_-]{43}/rs:fit:[0-9]{2,4}:[0-9]{2,4}'
    r'/plain/s3://img-dostavka/(?:catalog/)?'
    r'((?:uf/[0-9a-f]{3}/[0-9a-f]{32}|pim/goods/[0-9]+/image)/[0-9a-f]{32}\.(?:jpeg|jpg|png))@webp'
)


def image_asset(url):
    match = ASSET.fullmatch(url) if isinstance(url, str) else None
    return match[1] if match else None


def preview_assets(row):
    return [image_asset(url) for url in row.get('listing_photo_urls', ())]


def compatible_context(target, donor):
    return (target['source'] == donor['source'] == 'magnit'
            and target['channel'] == donor['channel'] == 'magnit_in_store'
            and target['scope'] == donor['scope'] == CATEGORY_SCOPE
            and target['schema'] == donor['schema']
            and branch_matches(target['store'], donor['store']))


def link_listing_fields(snapshots, target, donor):
    """Record immutable listing signatures. Detail evidence can be refreshed independently."""
    if target == donor or not compatible_context(snapshots.context(target), snapshots.context(donor)):
        raise ValueError('listing_field_context_unverified')
    with closing(sqlite3.connect(snapshots.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for ident in (target, donor):
            if not db.execute('SELECT 1 FROM deep_pages WHERE snapshot_id=? LIMIT 1', (ident,)).fetchone():
                raise ValueError('listing_field_pages_missing')
        db.execute('''CREATE TABLE IF NOT EXISTS deep_listing_field_links (
            target TEXT PRIMARY KEY, target_signature TEXT NOT NULL,
            donor TEXT NOT NULL, donor_signature TEXT NOT NULL)''')
        binding = (listing_signature(db, target), donor, listing_signature(db, donor))
        previous = db.execute('SELECT target_signature,donor,donor_signature FROM deep_listing_field_links WHERE target=?',
                              (target,)).fetchone()
        if previous is not None and previous != binding:
            raise ValueError('listing_field_link_conflict')
        db.execute('INSERT OR IGNORE INTO deep_listing_field_links VALUES (?,?,?,?)', (target, *binding))
    return {'target_snapshot_id': target, 'donor_snapshot_id': donor}


def linked_donor(snapshots, target):
    with closing(snapshots.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_listing_field_links'").fetchone():
            return None
        row = db.execute('SELECT target_signature,donor,donor_signature FROM deep_listing_field_links WHERE target=?',
                         (target,)).fetchone()
        if row:
            target_signature, donor, donor_signature = row
            if (listing_signature(db, target) == target_signature
                    and listing_signature(db, donor) == donor_signature):
                return donor
    return None


def prioritize_listing_details(snapshots, ident, candidates, quantity_skus, verify_photos):
    if not candidates or not linked_donor(snapshots, ident):
        return candidates
    rows = {row['sku']: row for page in snapshots.pages(ident) for row in page['rows']
            if row['sku'] in candidates}
    _, linked = reused_listing_fields(snapshots, ident, snapshots.context(ident), rows, snapshots.details(ident),
                                      datetime.now(timezone.utc))

    def priority(sku):
        evidence = linked.get(sku, {})
        if sku in quantity_skus or 'exact_name' not in evidence or verify_photos and 'photo' not in evidence:
            return 0
        return 2 if 'nutrition' in evidence else 1

    return {sku: candidates[sku] for sku in sorted(candidates, key=priority)}


def reused_listing_fields(snapshots, target, context, target_rows, local_details, clock):
    if (context['source'] != 'magnit' or context['channel'] != 'magnit_in_store'
            or context['scope'] != CATEGORY_SCOPE or not (donor := linked_donor(snapshots, target))
            or not compatible_context(context, snapshots.context(donor))):
        return None, {}
    earliest = clock - MAX_AGE
    donor_rows = {row['sku']: (page, row) for page in snapshots.pages(donor) for row in page['rows']}
    photos_by_sku = {row['sku']: preview_assets(row) for page in snapshots.pages(target) for row in page['rows']}
    target_uses = Counter(asset for assets in photos_by_sku.values() for asset in set(assets) if asset)
    details = snapshots.details(donor)
    donor_labels = snapshots.package_labels(donor)
    donor_first_assets = Counter(image_asset(urls[0]) for detail in details.values()
                                 if (urls := (detail.get('photo_gallery') or {}).get('urls')))
    checked_photos = [photo for detail in details.values()
                      if (photo := verified_photo('magnit', detail.get('photo_observation')))]
    donor_photo_assets = Counter(image_asset(photo['url']) for photo in checked_photos)
    donor_photo_digests = Counter(photo['sha256'] for photo in checked_photos)
    reused = {}
    for sku, current in target_rows.items():
        assets = photos_by_sku.get(sku)
        if not assets or not assets[0] or target_uses[assets[0]] != 1 or sku not in details or sku not in donor_rows:
            continue
        donor_page, prior = donor_rows[sku]
        detail = details[sku]
        gallery = (detail.get('photo_gallery') or {}).get('urls', ())
        if (not gallery or image_asset(gallery[0]) != assets[0] or donor_first_assets[assets[0]] != 1
                or not valid_time(detail.get('name_observed_at'), earliest, clock)):
            continue
        product = product_evidence(prior, donor_page, prior, current, detail, local_details.get(sku) or {},
                                   context['store']['id'], clock, donor_labels.get(sku))
        if (photo := product.get('photo')):
            asset = image_asset(photo['url'])
            if (not asset or asset not in assets or target_uses[asset] != 1 or donor_photo_assets[asset] != 1
                    or donor_photo_digests[photo['sha256']] != 1
                    or not valid_time(photo['checked_at'], earliest, clock)):
                product.pop('photo')
        if label := product.get('nutrition'):
            if valid_time(label['observed_at'], earliest, clock):
                label['source'] = 'catalog_linked_snapshot'
            else:
                product.pop('nutrition')
        if product:
            reused[sku] = product
    return donor, reused
