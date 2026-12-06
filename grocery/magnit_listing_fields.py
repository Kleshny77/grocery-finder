"""Reuse exact product fields between published listing snapshots of one branch."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import re
import sqlite3

from .catalog_category_fields import linked_windows, listing_signature, nutrition_agrees, product_evidence, valid_time
from .deep_catalog import (CATEGORY_SCOPE, NUTRITION_FIELDS, branch_matches, encoded, listing_gtin,
                           detail_field_matches_variant, pictured_package_evidence, unresolved_detail_conflicts)
from .product_media import verified_photo


MAX_AGE = timedelta(hours=24)
AUTOMATIC_SNAPSHOT_SCOPES = (CATEGORY_SCOPE, 'published_catalog')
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


def compatible_context(target, donor, *, scopes=(CATEGORY_SCOPE,)):
    return (target['source'] == donor['source'] == 'magnit'
            and target['channel'] == donor['channel'] == 'magnit_in_store'
            and target['scope'] in scopes and donor['scope'] in scopes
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
    if not candidates:
        return candidates
    manual = linked_donor(snapshots, ident)
    if not manual and not automatic_links(snapshots, ident):
        return candidates
    field_evidence = reused_listing_fields if manual else automatic_listing_fields
    rows = {row['sku']: row for page in snapshots.pages(ident) for row in page['rows']
            if row['sku'] in candidates}
    _, linked = field_evidence(snapshots, ident, snapshots.context(ident), rows, snapshots.details(ident),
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
    fields, _ = donor_field_evidence(snapshots,donor,context,target_rows,local_details,clock,
                                    listing_assets(snapshots,target))
    return donor, fields


def listing_assets(snapshots, target):
    photos = {row['sku']: preview_assets(row) for page in snapshots.pages(target) for row in page['rows']}
    uses = Counter(asset for assets in photos.values() for asset in set(assets) if asset)
    return photos, uses


def observed_codes(row, detail, labels):
    package = pictured_package_evidence('magnit',row,detail,labels)
    observed = package.get('conflicting_package_identities') or ()
    if identity := package.get('pictured_package_identity'):
        observed = (*observed,identity)
    codes = {entry['gtin'].zfill(14) for entry in observed}
    if gtin := listing_gtin(row):
        codes.add(gtin)
    return codes


def donor_field_evidence(snapshots, donor, context, target_rows, local_details, clock, target_assets, *, identities_required=False):
    earliest = clock - MAX_AGE
    donor_rows = {row['sku']: (page, row) for page in snapshots.pages(donor) for row in page['rows']}
    photos_by_sku, target_uses = target_assets
    details = snapshots.details(donor)
    donor_labels = snapshots.package_labels(donor)
    donor_first_assets = Counter(image_asset(urls[0]) for detail in details.values()
                                 if (urls := (detail.get('photo_gallery') or {}).get('urls')))
    checked_photos = [photo for detail in details.values()
                      if (photo := verified_photo('magnit', detail.get('photo_observation')))]
    donor_photo_assets = Counter(image_asset(photo['url']) for photo in checked_photos)
    donor_photo_digests = Counter(photo['sha256'] for photo in checked_photos)
    reused = {}
    witnesses = {}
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
            if identities_required:
                nutrition_at = detail.get('nutrition_observed_at')
                direct = (detail.get('nutrition') if valid_time(nutrition_at,earliest,clock)
                          and detail_field_matches_variant(detail,nutrition_at) else None)
                witnesses[sku] = {'gtins':observed_codes(prior,detail,donor_labels.get(sku)), 'nutrition':direct}
                if direct and unresolved_detail_conflicts(detail) & {'nutrition','nutrition_blocks'}:
                    product.setdefault('nutrition_conflict',{'state':'publisher_detail_changed','observed_at':nutrition_at})
    return reused, witnesses


def automatic_donor_ids(snapshots, context, target, skus, clock):
    if not skus:
        return []
    with closing(snapshots.connect()) as db:
        return [row[0] for row in db.execute('''SELECT DISTINCT s.id
            FROM deep_snapshots s JOIN deep_snapshot_details d ON d.snapshot_id=s.id
            LEFT JOIN deep_snapshot_decisions q ON q.snapshot_id=s.id
            WHERE s.id<>? AND json_extract(s.context,'$.source')='magnit'
            AND json_extract(s.context,'$.channel')='magnit_in_store'
            AND json_extract(s.context,'$.scope') IN (?,?)
            AND CAST(json_extract(s.context,'$.store.id') AS TEXT)=?
            AND COALESCE(json_extract(q.data,'$.status'),'')<>'quarantined'
            AND json_extract(d.data,'$.state')='verified'
            AND julianday(d.observed_at)>=julianday(?) AND d.sku IN (SELECT value FROM json_each(?))
            ORDER BY s.id''',(target,*AUTOMATIC_SNAPSHOT_SCOPES,str(context['store']['id']),
                (clock-MAX_AGE).isoformat(),encoded(list(skus))))]


def link_automatic_listing_fields(snapshots, target, clock):
    context = snapshots.context(target)
    if (context['source']!='magnit' or context['scope'] not in AUTOMATIC_SNAPSHOT_SCOPES
            or linked_donor(snapshots,target) or linked_windows(snapshots,target)):
        return 0
    target_rows = {row['sku']: row for page in snapshots.pages(target) for row in page['rows']}
    details = snapshots.details(target)
    assets = listing_assets(snapshots,target)
    relevant = {sku for sku,urls in assets[0].items() if urls and urls[0] and assets[1][urls[0]]==1}
    contributors = []
    for donor in automatic_donor_ids(snapshots,context,target,relevant,clock):
        if not compatible_context(context,snapshots.context(donor),scopes=AUTOMATIC_SNAPSHOT_SCOPES):
            continue
        fields, _ = donor_field_evidence(snapshots,donor,context,target_rows,details,clock,assets)
        if fields:
            contributors.append(donor)
    if not contributors:
        return 0
    with closing(sqlite3.connect(snapshots.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS deep_automatic_listing_links (
            target TEXT NOT NULL, donor TEXT NOT NULL, target_signature TEXT NOT NULL,
            donor_signature TEXT NOT NULL, PRIMARY KEY(target,donor))''')
        signature = listing_signature(db,target)
        db.execute('DELETE FROM deep_automatic_listing_links WHERE target=?',(target,))
        db.executemany('INSERT INTO deep_automatic_listing_links VALUES (?,?,?,?)',
            [(target,donor,signature,listing_signature(db,donor)) for donor in contributors])
    return len(contributors)


def automatic_links(snapshots, target):
    with closing(snapshots.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_automatic_listing_links'").fetchone():
            return []
        # Tree reports already hold a read transaction for every category together.
        db.execute('SAVEPOINT automatic_field_links')
        try:
            links = db.execute('''SELECT l.donor,l.target_signature,l.donor_signature
                FROM deep_automatic_listing_links l
                LEFT JOIN deep_snapshot_decisions q ON q.snapshot_id=l.donor
                WHERE l.target=? AND COALESCE(json_extract(q.data,'$.status'),'')<>'quarantined'
                ORDER BY l.donor''',(target,)).fetchall()
            if not links:
                return []
            signature = listing_signature(db,target)
            return [donor for donor,current,source in links if signature==current and listing_signature(db,donor)==source]
        finally:
            db.execute('RELEASE automatic_field_links')


def automatic_listing_fields(snapshots, target, context, rows, details, clock):
    if context['source']!='magnit' or context['scope'] not in AUTOMATIC_SNAPSHOT_SCOPES:
        return {}, {}
    donors = automatic_links(snapshots,target)
    if not donors:
        return {}, {}
    assets = listing_assets(snapshots,target)
    evidence = {}
    labels = snapshots.package_labels(target)
    for donor in donors:
        if not compatible_context(context,snapshots.context(donor),scopes=AUTOMATIC_SNAPSHOT_SCOPES):
            continue
        fields, witnesses = donor_field_evidence(snapshots,donor,context,rows,details,clock,assets,identities_required=True)
        for sku, product in fields.items():
            evidence.setdefault(sku,[]).append((donor,product,witnesses[sku]))
    rebuilt = {}
    conflicts = 0
    for sku, observations in evidence.items():
        codes = observed_codes(rows[sku],details.get(sku) or {},labels.get(sku))
        codes.update(*(witness['gtins'] for _,_,witness in observations))
        if len(codes)>1:
            conflicts += 1
            rebuilt[sku] = {'identity_conflict':{'source':'catalog_automatic_snapshots','gtins':sorted(codes),
                                                 'donor_snapshot_ids':[donor for donor,_,_ in observations]}}
            continue
        product = newest_evidence(observations)
        if product:
            rebuilt[sku] = product
    return {'automatic_donor_snapshot_ids':donors,'automatic_identity_conflicts':conflicts}, rebuilt


def newest_evidence(observations):
    rebuilt = {}
    nutrition_values = set()
    for donor, fields, _ in observations:
        for key, value in fields.items():
            if key=='nutrition':
                nutrition_values.add(tuple(value['value'][field] for field in ('basis',*NUTRITION_FIELDS)))
            order = 'checked_at' if key=='photo' else 'observed_at'
            if key not in rebuilt or value.get(order,'')>rebuilt[key].get(order,''):
                rebuilt[key] = value | {'donor_snapshot_id':donor}
                if key=='nutrition':
                    rebuilt[key]['source'] = 'catalog_automatic_snapshots'
    nutrition = (rebuilt.get('nutrition') or {}).get('value')
    contradictory = nutrition and any(not nutrition_agrees(nutrition,witness['nutrition'])
                                      for _,_,witness in observations)
    if len(nutrition_values)>1 or 'nutrition_conflict' in rebuilt or contradictory:
        rebuilt.pop('nutrition',None)
        rebuilt.setdefault('nutrition_conflict',{'state':'different_confirmed_labels',
            'donor_snapshot_ids':[donor for donor,_,witness in observations if witness['nutrition']]})
        rebuilt['nutrition_conflict']['source'] = 'catalog_automatic_snapshots'
    return rebuilt
