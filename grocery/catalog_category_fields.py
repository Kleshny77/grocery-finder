"""Project exact product evidence along a verified same-branch category relationship."""

from collections import Counter
from contextlib import closing
from hashlib import sha256
import sqlite3
from urllib.parse import parse_qs, urlsplit

from .catalog_category_audit import reconcile_category
from .coverage_signals import stamp
from .deep_catalog import (DETAIL_IDENTITY_REJECTIONS, NUTRITION_FIELDS, detail_field_matches_variant,
                           encoded, kbju_complete, listing_gtin, pictured_package_evidence,
                           snapshot_nutrition_evidence, unresolved_assortment_variant, unresolved_detail_conflicts)
from .normalize import amount_from_name, assorted_product, clean, legacy_multipack_total
from .product_media import verified_photo


def listing_signature(db, snapshot_id):
    pages = db.execute('''SELECT offset, content_hash, recorded_at FROM deep_pages
                          WHERE snapshot_id=? ORDER BY offset''', (snapshot_id,)).fetchall()
    return sha256(encoded(pages).encode()).hexdigest()


def link_category_fields(snapshots, request):
    if not snapshots.path.is_file():
        raise ValueError('snapshot_unknown')
    # Keep the listing windows fixed from reconciliation through link registration.
    with closing(sqlite3.connect(snapshots.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        result = reconcile_category(snapshots, request)
        if result['status'] != 'matched':
            return result
        if result['source'] != 'magnit' or result['channel'] != 'magnit_in_store':
            raise ValueError('category_field_source_unverified')
        if not result['variant_windows_rechecked']:
            raise ValueError('category_field_variant_windows_unverified')
        db.execute('''CREATE TABLE IF NOT EXISTS deep_category_field_links (
            child TEXT PRIMARY KEY, child_signature TEXT NOT NULL, parent_start TEXT NOT NULL,
            start_signature TEXT NOT NULL, parent_end TEXT NOT NULL, end_signature TEXT NOT NULL)''')
        start = (request.parent_start, listing_signature(db, request.parent_start))
        end = (request.parent_end, listing_signature(db, request.parent_end))
        for child in request.children:
            binding = (listing_signature(db, child), *start, *end)
            previous = db.execute('''SELECT child_signature,parent_start,start_signature,parent_end,end_signature
                                     FROM deep_category_field_links WHERE child=?''', (child,)).fetchone()
            if previous is not None and previous != binding:
                raise ValueError('category_field_link_conflict')
            db.execute('INSERT OR IGNORE INTO deep_category_field_links VALUES (?,?,?,?,?,?)', (child, *binding))
    return result | {'field_evidence_link': {'parent_snapshot_id': request.parent_end,
                                             'linked_children': len(request.children)}}


def linked_windows(snapshots, child):
    with closing(snapshots.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_category_field_links'").fetchone():
            return None
        binding = db.execute('''SELECT child_signature,parent_start,start_signature,parent_end,end_signature
                                FROM deep_category_field_links WHERE child=?''', (child,)).fetchone()
        if binding is None:
            return None
        child_signature, start, start_signature, end, end_signature = binding
        for snapshot_id, signature in ((child, child_signature), (start, start_signature), (end, end_signature)):
            if listing_signature(db, snapshot_id) != signature:
                return None
        return start, end


def listing_variant(row):
    title = clean(row.get('name'))
    if not title or assorted_product(title) or row.get('manufacturer_varies') is True or row.get('price_state') == 'excluded_adult':
        return None
    offer = row.get('offer') or {}
    if offer.get('catalog_product_id') not in (None, '', row['sku']):
        return None
    package = amount_from_name(title)
    basis = offer.get('price_basis')
    if basis == 'kg' and package[0] is None and offer.get('amount') is None and offer.get('amount_unit') == 'unknown':
        return row['sku'], title.casefold(), ('kg', None)
    if basis not in ('package', None) or package[0] is None:
        return None
    amount, unit = offer.get('amount'), offer.get('amount_unit')
    if amount is not None and (amount,unit) != package and not (
            offer.get('source') == 'magnit' and offer.get('sales_channel') == 'magnit_in_store'
            and legacy_multipack_total(title,amount,unit) is not None):
        return None
    return row['sku'], title.casefold(), package


def exact_detail_url(url, store_id, sku):
    if not isinstance(url, str):
        return False
    try:
        page = urlsplit(url)
    except ValueError:
        return False
    parameters = parse_qs(page.query)
    store_type = parameters.get('storetype', [])
    return (page.scheme == 'https' and page.netloc == 'magnit.ru'
            and page.path == f'/webgate/v2/goods/{sku}/stores/{store_id}'
            and len(store_type) == 1 and store_type[0].isascii() and store_type[0].isdecimal()
            and parameters.get('catalogtype') == ['1'])


def valid_time(value, earliest, clock):
    return (observed := stamp(value)) is not None and earliest <= observed <= clock


def observed_name(detail, title):
    return (detail_field_matches_variant(detail, detail.get('name_observed_at'))
            and clean(detail.get('verified_name')).casefold() == title)


def nutrition_agrees(candidate, other):
    if not other or not any(other.get(field) is not None for field in NUTRITION_FIELDS):
        return True
    return (candidate['basis'] == other.get('basis') and all(
        candidate[field] == other[field] for field in NUTRITION_FIELDS if other.get(field) is not None))


def product_evidence(start_row, donor_page, donor_row, target_row, donor, local, store_id, clock, donor_labels):
    if unresolved_assortment_variant('magnit', donor_row, donor) or unresolved_assortment_variant('magnit', target_row, local):
        return {}
    variant = listing_variant(target_row)
    if variant is None or any(listing_variant(row) != variant for row in (start_row, donor_row)):
        return {}
    gtins = {gtin for row in (start_row, donor_row, target_row) if (gtin := listing_gtin(row))}
    if len(gtins) > 1:
        return {}
    sku, title, _ = variant
    name_at = donor.get('name_observed_at')
    rejected = DETAIL_IDENTITY_REJECTIONS | {'card_not_found', 'context_unverified'}
    conflicts = unresolved_detail_conflicts(local)
    earliest = stamp(donor_page['observed_at'])
    source_url = donor.get('source_url')
    if (local.get('last_attempt_state') in rejected or donor.get('last_attempt_state') in rejected
            or 'identity' in conflicts
            or local.get('verified_name') and clean(local['verified_name']).casefold() != title
            or not exact_detail_url(source_url, store_id, sku) or not observed_name(donor, title)
            or earliest is None or not valid_time(name_at, earliest, clock)):
        return {}

    result = {}
    if not observed_name(local, title):
        result['exact_name'] = {'value': donor['verified_name'], 'observed_at': name_at, 'source_url': source_url}

    candidate = donor.get('nutrition')
    nutrition_at = donor.get('nutrition_observed_at')
    local_nutrition = local.get('nutrition')
    listing_label = (target_row.get('offer') or {}).get('nutrition')
    nutrition_conflicts = {'nutrition', 'nutrition_blocks'}
    package = pictured_package_evidence('magnit', donor_row, donor, donor_labels)
    donor_nutrition = snapshot_nutrition_evidence(donor_row, donor_page, donor, package, {})
    if donor_nutrition['state'] == 'conflicting':
        pictured = package.get('pictured_package_nutrition')
        partials = package.get('pictured_package_partial_labels',())
        if pictured and (not gtins or pictured['gtin'].zfill(14) in gtins):
            result['nutrition_conflict'] = {'pictured_package_nutrition':pictured,'source_url':source_url}
        elif partials and (not gtins or all(label['gtin'].zfill(14) in gtins for label in partials)):
            result['nutrition_conflict'] = {'pictured_package_partial_labels':partials,'source_url':source_url}
    elif (kbju_complete(candidate) and valid_time(nutrition_at, earliest, clock)
            and detail_field_matches_variant(donor, nutrition_at)
            and not nutrition_conflicts & (conflicts | unresolved_detail_conflicts(donor))
            and all(not kbju_complete(value) and nutrition_agrees(candidate, value)
                    for value in (local_nutrition, listing_label))):
        result['nutrition'] = {'value': candidate, 'observed_at': nutrition_at, 'source_url': source_url}

    photo = verified_photo('magnit', donor.get('photo_observation'))
    gallery = donor.get('photo_gallery') or {}
    local_photo = local.get('photo_observation') or {}
    local_gallery = local.get('photo_gallery')
    if (photo and gallery.get('observed_at') == name_at and photo['url'] in gallery.get('urls', ())
            and valid_time(photo['checked_at'], earliest, clock)
            and detail_field_matches_variant(donor, photo['checked_at'])
            and local_photo.get('state') not in ('working', 'not_found', 'invalid_image')
            and (local_gallery is None or photo['url'] in local_gallery.get('urls', ()))):
        result['photo'] = photo | {'source_url': source_url}
    return result


def reused_category_fields(snapshots, child, context, target_rows, local_details, clock):
    if context['source'] != 'magnit' or context['channel'] != 'magnit_in_store' or not context.get('category'):
        return None, {}, set()
    if not (windows := linked_windows(snapshots, child)):
        return None, {}, set()
    start, end = windows
    donors = {row['sku']: (page, row) for page in snapshots.pages(end) for row in page['rows']}
    earlier = {row['sku']: row for page in snapshots.pages(start) for row in page['rows']}
    details = snapshots.details(end)
    package_labels = snapshots.package_labels(end)
    photos = [photo for sku, detail in details.items() if sku in donors
              and (photo := verified_photo('magnit', detail.get('photo_observation')))]
    repeated_urls = Counter(photo['url'] for photo in photos)
    repeated_digests = Counter(photo['sha256'] for photo in photos)
    reused = {}
    for sku, target in target_rows.items():
        if sku in details and sku in donors and sku in earlier:
            donor_page, donor = donors[sku]
            fields = product_evidence(earlier[sku], donor_page, donor, target, details[sku],
                                      local_details.get(sku) or {}, context['store']['id'], clock,
                                      package_labels.get(sku))
            if (photo := fields.get('photo')) and (repeated_urls[photo['url']] > 1
                                                  or repeated_digests[photo['sha256']] > 1):
                fields.pop('photo')
            if fields:
                reused[sku] = fields
    return end, reused, set(details)


def snapshot_field_evidence(snapshots, ident, context, rows, details, clock):
    from .magnit_listing_fields import automatic_listing_fields, reused_listing_fields

    parent, fields, checked_by_parent = reused_category_fields(snapshots, ident, context, rows, details, clock)
    provenance = {}
    if parent:
        provenance['parent_snapshot_id'] = parent
        # A category link should preserve independent evidence for products
        # the parent never read directly, while keeping any direct rejection.
        rows = {sku: row for sku, row in rows.items() if sku not in checked_by_parent}
        if not rows:
            return provenance, fields
    donor, fallback = reused_listing_fields(snapshots, ident, context, rows, details, clock)
    if donor:
        return provenance | {'donor_snapshot_id': donor}, fallback | fields
    automatic, fallback = automatic_listing_fields(snapshots,ident,context,rows,details,clock)
    return provenance | automatic, fallback | fields


def reuse_summary(provenance, reused):
    counts = Counter(field for product in reused.values() for field in product)
    return provenance | {field: counts[field] for field in ('exact_name', 'nutrition', 'photo')}
