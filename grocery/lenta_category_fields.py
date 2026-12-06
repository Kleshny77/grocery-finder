"""Verify fields of exact variants in saved Lenta pickup categories."""

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
import time

from .catalog_fields import catalog_field_coverage
from .catalog_progress import card_observed_time, pass_key
from .deep_catalog import branch_card_freshness
from .lenta import PICKUP_CHANNEL
from .lenta_catalog import SCOPE, category_id, category_read_evidence
from .lenta_nutrition import LentaNutritionEvidence, merge_public_evidence, nutrition_panel, select_observation
from .lenta_photos import LentaPhotos, PhotoTarget, audit_photo_targets
from .models import Store
from .normalize import amount_from_name
from .offer_state import STOCK_MAX_AGE_SECONDS


MAX_CATEGORY_FIELD_ITEMS = 12
SCHEDULED_FIELD_ITEMS = 8
FAILED_CARD_COOLDOWN = 24 * 3600


def saved_category(progress, cursor):
    state = cursor['state']
    if cursor['status'] != 'complete' or (cid := category_id(state)) is None:
        return None
    expected_store = state['store']
    key = pass_key('lenta',expected_store['id'],PICKUP_CHANNEL,state['query'],str(cid))
    with closing(sqlite3.connect(progress.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        saved = db.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
    if not saved:
        return None
    row = json.loads(saved[0])
    if (row['complete'] and state.get('lenta_head_verified') is True
            and row.get('published_category') == category_read_evidence(state)
            and row['store'] == expected_store and set(row['ids']) == set(cursor['seen_ids'])):
        return row
    return None


def photo_targets(row):
    store = Store.model_validate(row['store'])
    known = row.get('variant_anchors',{})
    targets = {}
    for sku in row['ids']:
        anchor = known.get(sku,{})
        if anchor.get('exact_name') is not True:
            continue
        name, basis = anchor['name'], anchor['price_basis']
        amount, unit = amount_from_name(name) if basis == 'package' else (None,'unknown')
        urls = tuple(anchor['images']) if 'images' in anchor else None
        listed_at = card_observed_time(anchor.get('observed_at')) or row['last_observed_at']
        target = PhotoTarget(store,sku,name,basis,amount,unit,urls,listed_at)
        if identity := target.identity():
            targets[identity] = target
    return targets


def category_field_coverage(runtime, rows, clock):
    if not rows:
        return {}
    by_row = {row['key']:photo_targets(row) for row in rows}
    keys = sorted(set().union(*(targets.keys() for targets in by_row.values())))
    store = LentaPhotos(runtime)
    photos = store.lookup(keys,clock)
    donors = store.photo_donors(keys,clock)
    shared = {key:[photo for _,photo in entries] for key,entries in donors.items()}
    cards = store.category_cards(keys,clock)
    ledger = LentaNutritionEvidence(runtime)
    readings = ledger.variant_readings({(row_key,key):(key,target) for row_key,targets in by_row.items()
                                        for key,target in targets.items()},store,photos,cards,clock,donors=donors)
    result = {}
    for row in rows:
        working, availability, nutrition = set(), {}, {}
        reused_photos = 0
        published_nutrition = 0
        public_cards = 0
        manufacturer_cards = 0
        nutrition_conflicts = 0
        targets = by_row[row['key']]
        for key,target in targets.items():
            if (card := cards.get(key)) and card_stamp(card) >= target.listing_time:
                availability[target.id] = card
            card_images = availability.get(target.id,{}).get('images')
            proofs = target.relevant_proofs(photos.get(key,()),card_images=card_images)
            if proofs:
                working.add(target.id)
            elif target.matching_shared_proofs(shared.get(key,()),card_images):
                working.add(target.id)
                reused_photos += 1
            reviewed, publication, manufacturer = readings.get((row['key'],key),([],None,None))
            independent = select_observation(reviewed)
            label = merge_public_evidence(independent,publication,manufacturer)
            if label and label['state']=='conflicting':
                nutrition_conflicts += 1
            elif label:
                nutrition[target.id] = nutrition_panel(label)['values']['basis']
                published_nutrition += label['state']=='published_agree'
            elif publication:
                public_cards += 1
            elif manufacturer:
                manufacturer_cards += 1
        freshness = branch_card_freshness(row['ids'],row.get('sku_prices',{}),availability,
            datetime.fromtimestamp(clock,timezone.utc),stock_statuses={'available':'available','unavailable':'unavailable'})
        active = {sku for sku,card in availability.items() if card['published_availability'] in ('available','unavailable')
                  and 0 <= clock-card_stamp(card) <= freshness['stock_max_age_seconds']}
        result[row['key']] = {'catalog_field_coverage':catalog_field_coverage(row['ids'],
            reported_total=row['total'] if row['starts_at_zero'] and not row.get('total_changed') else None,
            price=row.get('sku_prices',{}),exact_name=(target.id for target in targets.values()),
            working_photo=working,availability=active,nutrition=nutrition),
            'freshness':freshness,'physical_shelf_verified':False,'single_retailer_revision_verified':False,
            'lenta_photo_reused_from_other_branch':reused_photos,
            'lenta_public_catalog_nutrition':{'confirmed':public_cards,'total':len(row['ids'])},
            'lenta_manufacturer_catalog_nutrition':{'confirmed':manufacturer_cards,'total':len(row['ids'])},
            'lenta_nutrition_sources':{'package_photo':len(nutrition)-published_nutrition,'conflicts':nutrition_conflicts,
                                       'manufacturer_and_retailer':published_nutrition}}
    return result


def card_stamp(card):
    return card_observed_time(card.get('observed_at')) or 0


def pending_targets(store, row, clock):
    targets = photo_targets(row)
    keys = list(targets)
    proofs = store.lookup(keys,clock)
    shared = store.lookup_other_branches(keys,clock)
    cards = store.category_cards(keys,clock)
    failures = store.category_failures(keys,clock,FAILED_CARD_COOLDOWN)
    pending = []
    for key,target in targets.items():
        if failures.get(key,0) >= target.listing_time:
            continue
        card = cards.get(key,{})
        current_card = card_stamp(card) >= target.listing_time
        card_images = card.get('images') if current_card else None
        has_photo = bool(target.relevant_proofs(proofs.get(key,()),card_images=card_images)
                         or target.matching_shared_proofs(shared.get(key,()),card_images))
        if not has_photo or not current_card:
            pending.append(target)
    return pending


def pickup_refresh_target(store, row, sku, clock):
    target = next((target for target in photo_targets(row).values() if target.id == sku), None)
    if target is None:
        return None, {'status':'lenta_pickup_sku_unknown'}
    key = target.identity()
    card = store.category_cards([key],clock).get(key,{})
    stamp = card_stamp(card)
    if (card.get('published_availability') in ('available','unavailable')
            and stamp >= target.listing_time and 0 <= clock-stamp <= STOCK_MAX_AGE_SECONDS):
        return None, {'status':'lenta_pickup_already_current','observed_at':card['observed_at']}
    failure = store.category_failures([key],clock,FAILED_CARD_COOLDOWN).get(key,0)
    if failure >= target.listing_time and failure > stamp:
        return None, {'status':'lenta_pickup_backoff','retry_after':failure + FAILED_CARD_COOLDOWN}
    return target, None


async def audit_fields(engine, queue_id, limit, *, expected_last_attempt, target_sku=None):
    from .catalog_progress import CatalogProgress
    from .preferences import sales_scope_allowed

    if not sales_scope_allowed('lenta',PICKUP_CHANNEL):
        return {'status':'excluded_channel'}
    async with engine.search_lock:
        cursor = engine.catalog_queue.get(queue_id)
        if cursor['last_attempt'] != expected_last_attempt:
            return {'status':'catalog_generation_changed'}
        runtime = engine.transport.runtime
        row = saved_category(CatalogProgress(runtime),cursor)
        if row is None:
            return {'status':'lenta_category_unverified'}
        store = LentaPhotos(runtime)
        clock = time.time()
        refusal = None
        if target_sku is None:
            targets = pending_targets(store,row,clock)[:limit]
        else:
            target, refusal = pickup_refresh_target(store,row,target_sku,clock)
            targets = [target] if target else []
        if targets:
            result = await audit_photo_targets(engine,targets,record_cards=True,refresh_pickup=target_sku is not None)
            failed = {target.identity() for target in targets
                      if (state := result['items'].get(target.id,{}).get('state'))
                      and state not in {'working','reused','access_refused','budget_exhausted','available','unavailable'}}
            store.record_category_failures(failed,time.time())
            if result['status'] == 'complete':
                if target_sku is None:
                    result['status'] = 'lenta_field_batch_read'
                else:
                    checked = result['items'].get(target_sku,{}).get('state')
                    result['status'] = ('lenta_pickup_read' if checked in ('available','unavailable')
                                        else 'lenta_pickup_unconfirmed')
        else:
            result = {'retailer_requests':0,'items':{}} | (refusal or {'status':'lenta_no_field_targets_ready'})
        if target_sku is not None:
            result['target_sku'] = target_sku
        return result | {'category_id':category_id(cursor['state']),'store_id':cursor['state']['store']['id'],
                         **category_field_coverage(runtime,[row],time.time())[row['key']]}
