"""Project current X5 queue product evidence into the normal direct offers."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from .catalog_labels import attach_x5_label_origin
from .catalog_progress import card_observed_time, observation_day
from .catalog_queue import CatalogQueue, cursor_channel
from .continuation import same_branch
from .models import Nutrition, Store
from .product_media import photo_binding, saved_photo
from .x5 import x5_detail_identity


MAX_AGE = 24 * 3600
PHOTO_SCOPE = 'x5_saved_product_photo'
INVALID_IDENTITY = {'variant_unverified','context_unverified'}


def current(stamp, read_at):
    observed = card_observed_time(stamp)
    return observed is not None and 0 <= read_at-observed <= MAX_AGE


def offer_key(offer):
    if (offer.source != 'pyaterochka' or offer.sales_channel != 'direct'
            or not offer.store_context_verified or not offer.store or offer.fulfillment != 'pickup'
            or offer.catalog_product_id != offer.id or offer.price_basis != 'package'):
        return None
    return x5_detail_identity({'sku':offer.id,'name':offer.name,'amount':offer.amount,'amount_unit':offer.amount_unit})


def without_saved_fields(offer):
    metrics = dict(offer.metrics)
    origin = metrics.get('nutrition_observation')
    updates = {}
    if (isinstance(origin,dict) and origin.get('scope')=='x5_store_product_detail'
            and origin.get('cache_hit') is True):
        metrics.pop('nutrition_observation')
        updates['nutrition'] = Nutrition()
    photo = metrics.get('product_photo')
    if isinstance(photo,dict) and photo.get('scope')==PHOTO_SCOPE:
        metrics.pop('product_photo')
        if photo.get('native_binding'):
            metrics['product_photo'] = photo['native_binding']
    if metrics != offer.metrics:
        updates['metrics'] = metrics
    return offer.model_copy(update=updates) if updates else offer


class X5ProductFields:
    def __init__(self,runtime):
        self.path = Path(runtime)/'catalog-queue.sqlite3'

    def _lookup(self,wanted,read_at):
        result = defaultdict(list)
        if not wanted or not self.path.is_file():
            return result
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                db.execute('BEGIN')
                bounds = ','.join('?' for _ in wanted)
                cursor = db.execute(f'''SELECT data FROM cursors WHERE json_extract(data,'$.source')='pyaterochka'
                    AND json_extract(data,'$.read_day')=?
                    AND json_extract(data,'$.state.store.id') IN ({bounds})''',(observation_day(read_at),*wanted))
                for raw, in cursor:
                    row = json.loads(raw)
                    if cursor_channel(row['state'])!='direct':
                        continue
                    store = Store.model_validate(row['state']['store'])
                    active = CatalogQueue._active_x5_details(db,row)
                    photos = [value['detail']['photo'] for value in active.values()
                              if value['detail'] and 'photo' in value['detail']]
                    digests = Counter(photo['sha256'] for photo in photos)
                    urls = Counter(photo['url'] for photo in photos)
                    for sku in wanted[store.id] & active.keys():
                        value = active[sku]
                        photo = (value['detail'] or {}).get('photo')
                        if photo and (digests[photo['sha256']]!=1 or urls[photo['url']]!=1):
                            photo = None
                        result[(store.id,sku)].append((store,value,photo))
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
            return {}
        return result

    def apply_offers(self,offers):
        wanted = defaultdict(set)
        keys = [offer_key(offer) for offer in offers]
        for offer,key in zip(offers,keys,strict=True):
            if key:
                wanted[offer.store.id].add(offer.id)
        read_at = time.time()
        found = self._lookup(wanted,read_at)
        return [apply_offer(offer,key,found.get((offer.store.id,offer.id),()),read_at) if key
                else without_saved_fields(offer) for offer,key in zip(offers,keys,strict=True)]


def apply_offer(offer,key,records,read_at):
    offer = without_saved_fields(offer)
    candidates = [(value,photo) for store,value,photo in records if same_branch(offer.store,store)]
    conflicting_since = max((value['listed'] for value,_ in candidates
                             if x5_detail_identity(value['anchor'])!=key),default=0)
    identity = [(value,photo) for value,photo in candidates if x5_detail_identity(value['anchor'])==key]
    invalid_since = max((value.get('last_attempt_at') or 0 for value,_ in identity
                         if value.get('last_attempt_state') in INVALID_IDENTITY),default=0)
    since = max(conflicting_since,invalid_since)
    verified = [(value['detail'],photo) for value,photo in identity
                if value['detail'] and value['detail']['state']=='verified'
                and current(value['detail']['observed_at'],read_at)
                and card_observed_time(value['detail']['observed_at'])>since]
    labels = [detail for detail,_ in verified if detail.get('basis_source_url') and detail.get('nutrition')]
    if labels and offer.nutrition.basis=='unknown':
        label = max(labels,key=lambda detail:card_observed_time(detail['observed_at']))
        updated = offer.model_copy(deep=True,update={'nutrition':Nutrition.model_validate(label['nutrition'])})
        attach_x5_label_origin(updated,{'basis':'100g','evidence_url':label['basis_source_url']},
                                label['source_url'],label['observed_at'],cache_hit=True)
        if 'nutrition_observation' in updated.metrics:
            offer = updated
    photos = [photo for _,photo in verified if photo and current(photo['checked_at'],read_at)
              and card_observed_time(photo['checked_at'])>since]
    if photos:
        photo = max(photos,key=lambda proof:card_observed_time(proof['checked_at']))
        native = saved_photo(offer)
        if not native or (photo['url'] in native['images'] and not native.get('verification')):
            binding = photo_binding(offer,key[0],offer.name,[photo['url']],photo['checked_at'])
            if binding:
                offer = offer.model_copy(deep=True)
                offer.metrics['product_photo'] = binding | {'scope':PHOTO_SCOPE,'verification':photo,
                                                            'native_binding':native}
    return offer
