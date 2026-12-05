"""Select outstanding card work from stable listings in the current branch menu."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import re

from .catalog_category_fields import snapshot_field_evidence
from .catalog_queue import CURSOR_FAILURE_COOLDOWN
from .coverage_signals import stamp
from .deep_catalog import (CatalogSnapshots, branch_matches, exact_detail_name, latest_listing_rows,
                           pictured_package_evidence, snapshot_nutrition_evidence, snapshot_photo_fields)
from .magnit_tree_evidence import batch_checkpoints, complete_listing, stored_menu


def scheduled_card_candidates(snapshots, ident, *, clock=None):
    clock = clock or datetime.now(timezone.utc)
    listing = latest_listing_rows(snapshots.pages(ident))
    rows = {sku: row for sku, (_, row) in listing.items()}
    quantities = {sku for sku, row in rows.items() if row['price_state']=='quantity_required'}
    checked = snapshots.details(ident)
    pending = snapshots.detail_candidates(ident, verify_photos=True, quantity_skus=quantities)
    oldest_retry = clock-timedelta(seconds=CURSOR_FAILURE_COOLDOWN)
    unsuccessful = {sku: detail.get('last_attempt_state',detail['state']) for sku, detail in checked.items()
                    if detail.get('last_attempt_state',detail['state'])!='verified'}
    failures = {sku for sku, state in unsuccessful.items() if state=='card_read_failed'}
    all_retries = snapshots.detail_candidates(ident, retry=True, verify_photos=True, quantity_skus=quantities) if failures else {}
    retries = {sku: name for sku, name in all_retries.items() if sku in failures
               and (checked_at := stamp(checked[sku].get('observed_at'))) and checked_at <= oldest_retry}
    work = {sku: name for sku, name in (pending | retries).items()
            if re.fullmatch(r'[0-9]{2,14}',sku) and (sku not in unsuccessful or sku in retries)}
    if not work:
        return work, retries.keys()
    context = snapshots.context(ident)
    _, inherited = snapshot_field_evidence(snapshots,ident,context,rows,checked,clock)
    conflicts = snapshots.photo_variant_conflicts(rows)
    photos = snapshot_photo_fields(context['source'],rows,checked,inherited,conflicts)
    labels = snapshots.package_labels(ident,variant_conflicts=conflicts)
    for sku in set(work):
        if sku in quantities and not checked.get(sku,{}).get('conditional_price_checked_at'):
            continue
        page, row = listing[sku]
        detail = checked.get(sku,{})
        reuse = inherited.get(sku,{})
        package = pictured_package_evidence(context['source'],row,detail,labels.get(sku))
        if ((exact_detail_name(row,detail) or 'exact_name' in reuse)
                and photos.get(sku,{}).get('state')=='confirmed'
                and 'values' in snapshot_nutrition_evidence(row,page,detail,package,reuse)):
            work.pop(sku)
    return work, retries.keys()


def current_field_checkpoint(snapshots, store, category, menu, ident):
    saved = batch_checkpoints(snapshots,store,{category['id']:category},menu).get(category['id'])
    return bool(complete_listing(saved) and saved['id']==ident)


def next_magnit_field_job(runtime, store):
    path = runtime/'catalog-progress.sqlite3'
    if not path.is_file():
        return None
    snapshots = CatalogSnapshots(path,read_only=True)
    with closing(snapshots.connect()) as db:
        saved = stored_menu(db,str(store['id']))
    if not saved:
        return None
    branch, menu, digest, first, last = saved
    if not branch_matches(branch,store):
        return None
    nodes = {node['id']: node for node in menu['nodes']}
    try:
        checkpoints = batch_checkpoints(snapshots,branch,nodes,{'menu_sha256':digest,
                                        'menu_first_observed_at':first,'menu_observed_at':last})
    except ValueError as error:
        if str(error)=='catalog_tree_changed':
            return None
        raise
    complete = ((category, checkpoint) for category, checkpoint in checkpoints.items() if complete_listing(checkpoint))
    for category, checkpoint in sorted(complete,key=lambda item:(item[1]['end'],item[0])):
        if scheduled_card_candidates(snapshots,checkpoint['id'])[0]:
            return {'snapshot_id':checkpoint['id'],'snapshot_category_id':category,
                    'snapshot_sort':checkpoint['sort']['type']}
    return None
