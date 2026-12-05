"""Reuse proven Dixy product fields independently of store price and stock."""
from contextlib import closing
from math import isfinite
from pathlib import Path
import json
import re
import sqlite3
import time
from urllib.parse import urljoin, urlsplit

from .catalog_progress import card_observed_time
from .deep_catalog import kbju_complete
from .dixy import BASE, article_code, dixy_article_anchor, linked_article
from .dixy_detail_fields import preferred_nutrition
from .market import canonical_text
from .models import Nutrition
from .normalize import amount_from_name, assorted_product, clean
from .product_media import photo_binding, saved_photo, verified_photo


LABEL_SCOPE = 'dixy_product_label'
INLINE_LABEL_SCOPE = 'general_product_detail'
FIELD_MAX_AGE = 30 * 24 * 60 * 60
CHANNELS = frozenset({'direct', 'dixy_web_store'})


def product_key(article, product_id, title, url):
    suffix = linked_article({'url':url})
    if (not suffix or not isinstance(product_id,str) or not re.fullmatch(r'[1-9][0-9]{0,19}',product_id)
            or not isinstance(title,str) or not 1 <= len(title) <= 500 or assorted_product(title)):
        return None
    title = clean(title)
    if not title or article is not None and (dixy_article_anchor({'id':article, 'name':title}) is None
                                            or article_code(article) != suffix):
        return None
    url = urlsplit(urljoin(BASE,url))._replace(query='',fragment='').geturl()
    return suffix, product_id, canonical_text(title), url


def offer_key(offer):
    if (offer.source != 'dixy' or offer.sales_channel not in CHANNELS or offer.fulfillment != 'pickup'
            or not offer.store_context_verified or offer.store is None):
        return None
    evidence = offer.metrics.get('catalog_read')
    article = evidence.get('network_index_article') if isinstance(evidence,dict) else None
    if offer.amount is not None and amount_from_name(offer.name) != (offer.amount, offer.amount_unit):
        return None
    return product_key(article, offer.catalog_product_id or offer.id, offer.name, offer.url)


def current_field(stamp, read_at):
    observed = card_observed_time(stamp)
    return observed if observed is not None and 0 <= read_at-observed <= FIELD_MAX_AGE else None


def photo_matches_candidates(photo, candidates):
    return bool(photo and (not candidates or photo['url'] in candidates))


def explicit_label(values):
    if not isinstance(values,dict) or values.get('basis') not in ('100g','100ml'):
        return None
    keys = ('kcal','protein','fat','carbs','fiber')
    nutrients = {key:values[key] for key in keys if values.get(key) is not None}
    ranges = values.get('ranges',{})
    if (not isinstance(ranges,dict) or not (nutrients or ranges)
            or any(type(value) not in (int,float) or not isfinite(value) or value<0 for value in nutrients.values())):
        return None
    for key, bounds in ranges.items():
        if (key not in keys or key in nutrients or not isinstance(bounds,list) or len(bounds)!=2
                or any(type(value) not in (int,float) or not isfinite(value) or value<0 for value in bounds)
                or bounds[0]>=bounds[1]):
            return None
    return Nutrition(basis=values['basis'],ranges=ranges,**nutrients)


def audited_fields(article, anchor, observation, read_at):
    if not isinstance(anchor,dict) or not isinstance(observation,dict):
        return None
    url, product_id = anchor.get('url'), anchor.get('product_id')
    key = product_key(article, product_id, anchor.get('title'), url)
    if (key is None or url != key[3] or observation.get('identity') !=
            {'article':article, 'product_id':product_id, 'source_url':url}
            or product_key(article,product_id,observation.get('exact_name'),url) != key):
        return None
    origin = observation.get('observed_at')
    observed = card_observed_time(origin)
    address_stamp = anchor.get('address_observed_at')
    earliest = max(card_observed_time(anchor.get(field)) or 0
                   for field in ('address_observed_at','price_observed_at'))
    public = observation.get('status') == 'verified'
    addressed = (observation.get('exact_name_source') == 'address_card'
                 and card_observed_time(address_stamp) is not None
                 and observation.get('exact_name_observed_at') == address_stamp)
    if observed is None or not earliest <= observed <= read_at or not (public or addressed):
        return None

    address_label = anchor.get('address_nutrition') if address_stamp else None
    public_label = observation.get('nutrition') if public else None
    label = preferred_nutrition(public_label,address_label)
    if label is not None and label is address_label:
        origin = address_stamp
    parsed = explicit_label(label)
    nutrition_time = current_field(origin,read_at) if parsed is not None else None
    nutrition = {'stamp':origin, 'values':parsed.model_dump(exclude_none=True)} if nutrition_time is not None else None

    photo = verified_photo('dixy',observation.get('photo'))
    photo_time = current_field(photo['checked_at'],read_at) if photo else None
    address_photos = anchor.get('address_photo_candidates')
    if not isinstance(address_photos,list):
        address_photos = ()
    if photo_time is None or photo_time < observed or not public and photo['url'] not in address_photos:
        photo, photo_time = None, None
    if nutrition is None and photo is None:
        return None
    return (*key, nutrition_time, json.dumps(nutrition) if nutrition else None,
            photo_time, json.dumps(photo) if photo else None)


def label_entry(row, read_at):
    if isinstance(row,dict) and current_field(row.get('stamp'),read_at) is not None:
        if label := explicit_label(row.get('values')):
            return label, row['stamp']
    return None


def saved_label(raw, read_at):
    try:
        row = json.loads(raw) if raw else None
    except (ValueError,TypeError):
        return None
    if (latest := label_entry(row,read_at)) is None:
        return None
    prior = label_entry(row.get('compatible_full'),read_at)
    if prior and card_observed_time(prior[1]) <= card_observed_time(latest[1]):
        latest_values = latest[0].model_dump(exclude_none=True)
        earlier_values = prior[0].model_dump(exclude_none=True)
        if preferred_nutrition(latest_values,earlier_values) is earlier_values:
            return prior
    return latest


def preserve_compatible_label(db, record, read_at):
    *key, nutrition_time, nutrition, photo_time, photo = record
    if nutrition is None:
        return record
    current = json.loads(nutrition)
    if kbju_complete(current['values']):
        return record
    previous = db.execute('''SELECT nutrition FROM product_fields
        WHERE (article,product_id,title,url)=(?,?,?,?) AND nutrition_time BETWEEN ? AND ?''',
        (*key,read_at-FIELD_MAX_AGE,nutrition_time)).fetchone()
    if previous and (earlier := saved_label(previous[0],read_at)):
        prior_values = earlier[0].model_dump(exclude_none=True)
        if preferred_nutrition(current['values'],prior_values) is prior_values:
            current['compatible_full'] = {'stamp':earlier[1], 'values':prior_values}
            return (*key,nutrition_time,json.dumps(current),photo_time,photo)
    return record


class DixyProductFields:
    def __init__(self, runtime):
        self.path = Path(runtime)/'dixy-product-fields.sqlite3'

    def publish(self, anchors, observations):
        read_at = time.time()
        records = [row for article, observation in observations.items() if article in anchors
                   and (row := audited_fields(article,anchors[article],observation,read_at))]
        if not records:
            return 0
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.path,timeout=0.25)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS product_fields (
                article TEXT NOT NULL, product_id TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
                nutrition_time REAL, nutrition TEXT, photo_time REAL, photo TEXT,
                PRIMARY KEY (article, product_id, title, url))''')
            rows = [preserve_compatible_label(db,record,read_at) for record in records]
            return db.executemany('''INSERT INTO product_fields VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT (article,product_id,title,url) DO UPDATE SET
                    nutrition_time=CASE WHEN excluded.nutrition_time>COALESCE(product_fields.nutrition_time,0)
                        THEN excluded.nutrition_time ELSE product_fields.nutrition_time END,
                    nutrition=CASE WHEN excluded.nutrition_time>COALESCE(product_fields.nutrition_time,0)
                        THEN excluded.nutrition ELSE product_fields.nutrition END,
                    photo_time=CASE WHEN excluded.photo_time>COALESCE(product_fields.photo_time,0)
                        THEN excluded.photo_time ELSE product_fields.photo_time END,
                    photo=CASE WHEN excluded.photo_time>COALESCE(product_fields.photo_time,0)
                        THEN excluded.photo ELSE product_fields.photo END
                WHERE excluded.nutrition_time>COALESCE(product_fields.nutrition_time,0)
                    OR excluded.photo_time>COALESCE(product_fields.photo_time,0)''',rows).rowcount

    def _lookup(self, keys, read_at):
        matches = {}
        if not keys or not self.path.is_file():
            return matches
        try:
            with closing(sqlite3.connect(f'{self.path.resolve().as_uri()}?mode=ro',uri=True,timeout=0.1)) as db:
                # Bound SQLite parameter use and only fetch exact product keys.
                for start in range(0,len(keys),100):
                    window = keys[start:start+100]
                    columns = ','.join('(?,?,?,?)' for _ in window)
                    rows = db.execute(f'''SELECT article,product_id,title,url,nutrition,photo FROM product_fields
                        WHERE (article,product_id,title,url) IN (VALUES {columns})
                        AND (nutrition_time BETWEEN ? AND ? OR photo_time BETWEEN ? AND ?)''',
                        (*[value for key in window for value in key],
                         read_at-FIELD_MAX_AGE,read_at,read_at-FIELD_MAX_AGE,read_at))
                    matches.update({tuple(row[:4]):row[4:] for row in rows})
        except (OSError, sqlite3.Error):
            return {}
        return matches

    def lookup_observations(self, keys, read_at):
        found = self._lookup(list(dict.fromkeys(keys)),read_at)
        observations = {}
        for key,(raw_label,raw_photo) in found.items():
            photo = None
            if raw_photo:
                try:
                    proof = verified_photo('dixy',json.loads(raw_photo))
                    if proof and current_field(proof['checked_at'],read_at) is not None:
                        photo = proof
                except (ValueError, TypeError):
                    pass
            observations[key] = saved_label(raw_label,read_at),photo
        return observations

    def apply_offers(self, offers):
        read_at = time.time()
        identities = [offer_key(offer) for offer in offers]
        found = self.lookup_observations((key for key in identities if key),read_at)
        return [apply_fields(offer,key,found.get(key,(None,None)),read_at) if key else offer
                for offer,key in zip(offers,identities,strict=True)]


def apply_fields(offer, key, saved, read_at):
    """Keep live label evidence and replace only fields from this supplement."""
    updates = {}
    metrics = dict(offer.metrics)
    source_label = metrics.get('nutrition_observation')
    from_audit = isinstance(source_label,dict) and source_label.get('scope') == LABEL_SCOPE
    previous_label = (current_field(source_label.get('observed_at'),read_at)
                      if from_audit and source_label.get('source_url') == key[3] else None)
    if from_audit and previous_label is None:
        updates['nutrition'] = Nutrition()
        metrics.pop('nutrition_observation')

    saved_label, photo = saved
    if saved_label:
        label, stamp = saved_label
        use_saved = offer.nutrition.basis == 'unknown' or from_audit
        if (isinstance(source_label,dict) and source_label.get('scope') == INLINE_LABEL_SCOPE
                and source_label.get('source_url') == key[3]
                and current_field(source_label.get('observed_at'),read_at) is not None):
            cached_values = label.model_dump(exclude_none=True)
            inline_values = offer.nutrition.model_dump(exclude_none=True)
            use_saved = preferred_nutrition(inline_values,cached_values) is cached_values
        if use_saved and (previous_label is None or card_observed_time(stamp) >= previous_label):
            updates['nutrition'] = label
            metrics['nutrition_observation'] = {'scope':LABEL_SCOPE, 'observed_at':stamp,
                                                 'source_url':key[3], 'cache_hit':True}

    raw_binding = metrics.get('product_photo')
    binding = saved_photo(offer)
    existing = ((binding or {}).get('verification') or {}).get('checked_at')
    previous_photo = current_field(existing,read_at)
    if isinstance(raw_binding,dict) and 'verification' in raw_binding and previous_photo is None:
        metrics['product_photo'] = {field:value for field,value in raw_binding.items() if field != 'verification'}
    if (photo_matches_candidates(photo,(binding or {}).get('images'))
            and (previous_photo is None or card_observed_time(photo['checked_at']) >= previous_photo)):
        bound = binding or photo_binding(offer,key[1],offer.name,[photo['url']],photo['checked_at'])
        if bound:
            metrics['product_photo'] = bound | {'verification':photo}

    if metrics != offer.metrics:
        updates['metrics'] = metrics
    return offer.model_copy(update=updates) if updates else offer
