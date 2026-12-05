"""Read exact Magnolia fields from the current addressed category generation."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from math import isfinite
from pathlib import Path
import sqlite3
from time import time
from typing import NamedTuple

from .catalog_progress import card_observed_time
from .magnolia import BASE, _variant_name, product_path
from .magnolia_fields import MEASURE_BY_BASIS, NUTRITION_FIELDS, _anchor, missing_nutrition_fields
from .models import Nutrition, Store
from .normalize import amount_from_name, assorted_product
from .product_media import photo_binding, saved_photo, verified_photo


FIELD_SCOPE = 'magnolia_product_label'
FIELD_MAX_AGE = 24 * 3600


def _current(stamp, read_at):
    value = card_observed_time(stamp)
    return value is not None and 0 <= read_at-value <= FIELD_MAX_AGE


def _offer_key(offer):
    if (offer.source != 'magnolia' or offer.sales_channel != 'direct' or not offer.store_context_verified
            or offer.fulfillment != 'pickup' or offer.store is None
            or not isinstance(sku := offer.catalog_product_id,str) or not sku.isascii() or not sku.isdecimal()
            or offer.id != offer.store.id+':'+sku or assorted_product(offer.name)):
        return None
    path = product_path(offer.url)
    measure = MEASURE_BY_BASIS.get(offer.price_basis)
    if not path or not measure or (offer.amount is not None
            and amount_from_name(offer.name) != (offer.amount,offer.amount_unit)):
        return None
    return sku,_variant_name(offer.name),path,measure


def _label(raw, url, *, allow_partial=False):
    if not isinstance(raw,dict) or raw.get('basis') not in {'100g','100ml'}:
        return None
    names = (*NUTRITION_FIELDS, 'fiber')
    values = {key:raw[key] for key in names if raw.get(key) is not None}
    ranges = raw.get('ranges') or {}
    if (not isinstance(ranges,dict) or any(type(value) not in (int,float) or not isfinite(value) or value<0
                                         for value in values.values())):
        return None
    for key,bounds in ranges.items():
        if (key not in names or key in values or not isinstance(bounds,list) or len(bounds)!=2
                or any(type(value) not in (int,float) or not isfinite(value) for value in bounds)
                or not 0 <= bounds[0] < bounds[1]):
            return None
    missing = missing_nutrition_fields(values | {'ranges':ranges})
    if len(missing)==len(NUTRITION_FIELDS) or (missing and not allow_partial):
        return None
    return Nutrition(basis=raw['basis'],evidence=url,ranges=ranges,
                     mass_scope=raw.get('mass_scope','unknown'),**values)


def _proof(row, sku, fields, read_at, *, allow_partial_label=False):
    anchor = (row.get('variant_anchors') or {}).get(sku)
    if not isinstance(anchor,dict) or not isinstance(fields,dict) or sku not in row.get('ids',[]):
        return None
    photos = anchor.get('photo_urls')
    if (not isinstance(photos,list) or _anchor(sku,anchor.get('name'),anchor.get('path'),anchor.get('measure'),photos) != anchor
            or fields.get('variant_anchor') != anchor or assorted_product(anchor['name'])):
        return None
    observed = card_observed_time(fields.get('observed_at'))
    if (observed is None
            or not row['started_at'] <= observed <= read_at
            or fields.get('source_url') != BASE+anchor['path']):
        return None
    if fields.get('detail_status') in {'identity_changed','not_found'}:
        return anchor,None,None,fields
    if (fields.get('detail_status') != 'verified' or not isinstance(fields.get('exact_name'),str)
            or _variant_name(fields['exact_name']) != _variant_name(anchor['name'])):
        return None
    label = (_label(fields.get('nutrition'),fields['source_url'],allow_partial=allow_partial_label)
             if _current(fields['observed_at'],read_at) else None)
    photo = verified_photo('magnolia',fields.get('photo'))
    if (photo is not None and (not _current(photo['checked_at'],read_at)
            or card_observed_time(photo['checked_at']) < observed
            or not isinstance(fields.get('photo_candidates'),list)
            or photo['url'] not in fields['photo_candidates'])):
        photo = None
    return anchor,label,photo,fields


def _category_lineage(row):
    category = row.get('published_category') or {}
    return tuple((item['path'],item['title']) for item in category.get('path_titles',()))


def _variant(anchor):
    return _variant_name(anchor['name']),anchor['path'],anchor['measure']


def _listed_urls(row):
    return Counter(url for anchor in row.get('variant_anchors',{}).values() for url in anchor.get('photo_urls',()))


def _fresh_category(row, read_at):
    observed = row.get('last_observed_at')
    return row.get('complete') is True and type(observed) in (float,int) and 0 <= read_at-observed <= FIELD_MAX_AGE


def _distinct_previews(anchor, counts):
    previews = frozenset(anchor['photo_urls'])
    return previews if all(counts[url]==1 for url in previews) else frozenset()


class CategoryFieldProof(NamedTuple):
    store: Store
    lineage: tuple[tuple[str,str], ...]
    complete: bool
    anchor: dict
    label: Nutrition | None
    photo: dict | None
    observation: dict
    previews: frozenset[str]


def category_field_index(rows, fields, read_at):
    """Index current direct proofs once, including contradictory card observations."""
    index = defaultdict(list)
    for row in rows:
        observations = fields.get(row['key'])
        if (not observations or row['source']!='magnolia' or row['channel']!='direct'
                or row.get('scope')!='published_product_category'):
            continue
        store = Store.model_validate(row['store'])
        lineage = _category_lineage(row)
        if not store.address or not lineage:
            continue
        proofs = {}
        for sku, entry in observations.items():
            try:
                proof = _proof(row,sku,entry,read_at,allow_partial_label=True)
            except (KeyError,TypeError,ValueError,OverflowError):
                continue
            if proof and _current(entry['observed_at'],read_at):
                proofs[sku] = proof
        urls = _listed_urls(row)
        hashes = Counter(photo['sha256'] for _,_,photo,_ in proofs.values() if photo)
        verified_urls = Counter(photo['url'] for _,_,photo,_ in proofs.values() if photo)
        complete = _fresh_category(row,read_at)
        for sku,(anchor,label,photo,entry) in proofs.items():
            previews = _distinct_previews(anchor,urls)
            if photo and (not previews or hashes[photo['sha256']]!=1 or verified_urls[photo['url']]!=1):
                photo = None
            index[store.id,sku].append(CategoryFieldProof(store,lineage,complete,anchor,label,photo,entry,previews))
    return index


def reusable_category_fields(target, index, read_at):
    from .continuation import same_branch

    if not _fresh_category(target,read_at):
        return {}
    store = Store.model_validate(target['store'])
    lineage = _category_lineage(target)
    if not store.address or not lineage:
        return {}
    urls = _listed_urls(target)
    reused = {}
    for sku,anchor in target.get('variant_anchors',{}).items():
        if assorted_product(anchor['name']):
            continue
        variant = _variant(anchor)
        previews = _distinct_previews(anchor,urls)
        branch = [row for row in index.get((store.id,sku),()) if same_branch(row.store,store)]
        conflict_at = max((card_observed_time(row.observation['observed_at']) for row in branch
                           if row.observation['detail_status']!='verified' or _variant(row.anchor)!=variant),default=0)
        labels, photos = [], []
        for donor in branch:
            chain = donor.lineage
            prefix = min(len(lineage),len(chain))
            if (not donor.complete or len(lineage)==len(chain) or lineage[:prefix]!=chain[:prefix]
                    or _variant(donor.anchor)!=variant or donor.observation['detail_status']!='verified'):
                continue
            observed = card_observed_time(donor.observation['observed_at'])
            if observed <= conflict_at:
                continue
            labels.append((observed,donor.label))
            if donor.photo and previews and (donor.photo['url'] in previews or previews==donor.previews):
                photos.append(donor.photo)
        result = {}
        local = target.get('sku_fields',{}).get(sku,{})
        if labels and local.get('detail_status') != 'verified':
            stamp,label = max(labels,key=lambda pair:pair[0])
            if label and all(other==label for seen,other in labels if seen==stamp):
                missing = missing_nutrition_fields(label.model_dump())
                evidence = {'basis':label.basis,'observed_at':stamp}
                if missing:
                    result['partial_nutrition'] = {**evidence,'missing_fields':missing}
                else:
                    result['nutrition'] = evidence
        if photos:
            newest = max(photos,key=lambda proof:card_observed_time(proof['checked_at']))
            revoked_at = max((card_observed_time(photo['checked_at']) or 0
                              for row in branch if _variant(row.anchor)==variant
                              and (photo := row.observation.get('photo')) and photo.get('state') in {'not_found','invalid_image'}
                              and newest['url'] in row.observation.get('photo_candidates',())),default=0)
            if card_observed_time(newest['checked_at']) > revoked_at:
                result['photo'] = newest
        if result:
            reused[sku] = result
    hashes = {}
    for sku in target['ids']:
        fields = target.get('sku_fields',{}).get(sku,{})
        photo = verified_photo('magnolia', fields.get('photo')) or reused.get(sku,{}).get('photo')
        if photo:
            hashes[sku] = photo['sha256']
    shared = Counter(hashes.values())
    for sku, fields in reused.items():
        if fields.get('photo') and shared[fields['photo']['sha256']]>1:
            del fields['photo']
    return reused


def _without_previous_supplement(offer):
    if offer.source != 'magnolia':
        return offer
    metrics = dict(offer.metrics)
    updates = {}
    origin = metrics.get('nutrition_observation')
    if isinstance(origin,dict) and origin.get('scope') == FIELD_SCOPE:
        updates['nutrition'] = Nutrition()
        metrics.pop('nutrition_observation')
    photo = metrics.get('product_photo')
    if isinstance(photo,dict) and photo.get('scope') == FIELD_SCOPE:
        metrics.pop('product_photo')
    if metrics != offer.metrics:
        updates['metrics'] = metrics
    return offer.model_copy(update=updates) if updates else offer


class MagnoliaProductFields:
    def __init__(self,runtime):
        self.path = Path(runtime)/'catalog-progress.sqlite3'

    def _lookup(self,skus,stores,read_at):
        found = []
        if not skus or not self.path.is_file():
            return found
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                db.execute('BEGIN')
                seen = set()
                for start in range(0,len(skus),200):
                    window = skus[start:start+200]
                    placeholders = ','.join('?' for _ in window)
                    rows = db.execute(f'''SELECT p.key,p.data FROM passes p
                        WHERE json_extract(p.data,'$.source')='magnolia'
                        AND json_extract(p.data,'$.channel')='direct'
                        AND json_extract(p.data,'$.scope')='published_product_category'
                        AND json_extract(p.data,'$.store.id') IN (SELECT value FROM json_each(?))
                        AND EXISTS(SELECT 1 FROM magnolia_field_observations f WHERE f.pass_key=p.key
                          AND f.generation=json_extract(p.data,'$.started_at') AND f.sku IN ({placeholders}))''',
                        (json.dumps(stores),*window)).fetchall()
                    for key,data in rows:
                        if key in seen:
                            continue
                        seen.add(key)
                        try:
                            row = json.loads(data)
                            store = Store.model_validate(row['store'])
                            proofs = []
                            for sku,raw in db.execute('''SELECT sku,data FROM magnolia_field_observations
                                    WHERE pass_key=? AND generation=?''',(key,row['started_at'])):
                                try:
                                    proof = _proof(row,sku,json.loads(raw),read_at)
                                except (KeyError,TypeError,ValueError,OverflowError):
                                    continue
                                if proof:
                                    proofs.append((sku,proof))
                            urls = Counter(proof[2]['url'] for _,proof in proofs if proof[2])
                            hashes = Counter(proof[2]['sha256'] for _,proof in proofs if proof[2])
                            for sku,(anchor,label,photo,fields) in proofs:
                                if photo and (urls[photo['url']]!=1 or hashes[photo['sha256']]!=1):
                                    photo = None
                                if sku in skus:
                                    found.append((store,anchor,label,photo,fields))
                        except (KeyError,TypeError,ValueError,OverflowError):
                            continue
        except (OSError,sqlite3.Error):
            return []
        return found

    def apply_offers(self,offers):
        from .continuation import same_branch

        offers = [_without_previous_supplement(offer) for offer in offers]
        keys = [_offer_key(offer) for offer in offers]
        skus = list(dict.fromkeys(key[0] for key in keys if key))
        stores = list(dict.fromkeys(offer.store.id for offer,key in zip(offers,keys,strict=True) if key))
        found = self._lookup(skus,stores,time())
        result = []
        for offer,key in zip(offers,keys,strict=True):
            metrics,updates = dict(offer.metrics),{}
            branch = [(anchor,label,photo,fields) for store,anchor,label,photo,fields in found
                      if key and key[0] == anchor['sku'] and same_branch(offer.store,store)]
            conflicts = [card_observed_time(fields['observed_at']) for anchor,_,_,fields in branch
                         if fields['detail_status'] != 'verified'
                         or key != (anchor['sku'],_variant_name(anchor['name']),anchor['path'],anchor['measure'])]
            latest_conflict = max(conflicts,default=0)
            matches = [(anchor,label,photo,fields) for anchor,label,photo,fields in branch
                       if key == (anchor['sku'],_variant_name(anchor['name']),anchor['path'],anchor['measure'])
                       and fields['detail_status'] == 'verified'
                       and card_observed_time(fields['observed_at']) > latest_conflict]
            labels = [(fields['observed_at'],label,fields) for _,label,_,fields in matches if label]
            if labels and offer.nutrition.basis == 'unknown':
                stamp,label,fields = max(labels,key=lambda entry:card_observed_time(entry[0]))
                updates['nutrition'] = label
                metrics['nutrition_observation'] = {'scope':FIELD_SCOPE,'source_url':fields['source_url'],
                                                    'observed_at':stamp,'cache_hit':True}
            photos = [(photo,anchor,fields) for anchor,_,photo,fields in matches if photo]
            if photos:
                photo,anchor,fields = max(photos,key=lambda entry:card_observed_time(entry[0]['checked_at']))
                native = saved_photo(offer)
                known_urls = set(anchor['photo_urls']) | {photo['url']}
                current = (native or {}).get('verification')
                if ((not native or not anchor['photo_urls'] or known_urls.intersection(native['images']))
                        and (not current or card_observed_time(current['checked_at']) < card_observed_time(photo['checked_at']))):
                    binding = photo_binding(offer,key[0],offer.name,[photo['url']],fields['observed_at'])
                    if binding:
                        metrics['product_photo'] = binding | {'scope':FIELD_SCOPE,'cache_hit':True,
                                                              'source_url':fields['source_url'],'verification':photo}
            if metrics != offer.metrics:
                updates['metrics'] = metrics
            result.append(offer.model_copy(update=updates) if updates else offer)
        return result

    def apply(self,offer):
        return self.apply_offers([offer])[0]
