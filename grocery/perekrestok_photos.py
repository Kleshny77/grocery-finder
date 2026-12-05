"""Images corroborated by the matching address feed and a public CDN read."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from .catalog_progress import card_observed_time
from .product_media import photo_binding, saved_photo, verified_photo


SOURCE = 'perekrestok'
PHOTO_MAX_AGE_SECONDS = 30 * 24 * 60 * 60


def photo_records(seed, report, store_id, read_at):
    from .perekrestok_catalog import category_label_queue, category_label_resume, category_photo_resume
    from .perekrestok_labels import exact_identity

    queue = category_label_queue(seed,store_id)
    if (not isinstance(report,dict) or report.get('sales_channel') != 'direct'
            or report.get('store_id') != queue['store_id'] or report.get('category_id') != queue['category_id']):
        raise ValueError('photo_report_context_unverified')
    # This binds the report fingerprint to the exact address, category and
    # windows before any photo proof is projected.
    category_label_resume(report,queue)
    checks = category_photo_resume(report,queue)
    digests = Counter(check['sha256'] for check in checks.values() if check['state'] == 'working')
    records = []
    for sku, check in checks.items():
        photo = verified_photo(SOURCE,check)
        if photo is None or digests[photo['sha256']] != 1:
            continue
        stamp = card_observed_time(photo['checked_at'])
        identity = exact_identity(sku,queue['candidates'][sku],weighted=sku in queue['weighted_skus'])
        if identity and stamp is not None and 0 <= read_at-stamp <= PHOTO_MAX_AGE_SECONDS:
            listed_at = check.get('evidence_listed_at',check['observed_at'])
            records.append((*identity,photo['url'],listed_at,stamp,json.dumps(photo)))
    return records


def offer_identity(offer):
    from .perekrestok_labels import exact_offer_identity

    if (offer.source != SOURCE or offer.sales_channel != 'direct' or not offer.store_context_verified
            or not offer.store or offer.fulfillment != 'pickup'):
        return None
    return exact_offer_identity(offer)


class PerekrestokPhotos:
    def __init__(self, runtime):
        self.path = Path(runtime) / 'perekrestok-photos.sqlite3'

    def publish(self, seed, report, store_id):
        records = photo_records(seed,report,store_id,time.time())
        if not records:
            return 0
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS photos(
                sku TEXT NOT NULL, title TEXT NOT NULL, amount REAL NOT NULL, unit TEXT NOT NULL,
                url TEXT NOT NULL, listed_at TEXT NOT NULL, checked_at REAL NOT NULL, proof TEXT NOT NULL,
                PRIMARY KEY (sku,title,amount,unit,url))''')
            return db.executemany('''INSERT INTO photos VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT (sku,title,amount,unit,url) DO UPDATE SET
                    listed_at=excluded.listed_at, checked_at=excluded.checked_at, proof=excluded.proof
                WHERE excluded.checked_at>photos.checked_at''',records).rowcount

    def lookup(self, identities, read_at):
        found = {}
        if not identities or not self.path.is_file():
            return found
        try:
            with closing(sqlite3.connect(f'{self.path.resolve().as_uri()}?mode=ro',uri=True,timeout=0.1)) as db:
                for start in range(0,len(identities),100):
                    window = identities[start:start+100]
                    columns = ','.join('(?,?,?,?)' for _ in window)
                    rows = db.execute(f'''SELECT sku,title,amount,unit,url,listed_at,checked_at,proof FROM photos
                        WHERE (sku,title,amount,unit) IN (VALUES {columns}) AND checked_at BETWEEN ? AND ?
                        ORDER BY checked_at DESC,url''',
                        (*[value for key in window for value in key],read_at-PHOTO_MAX_AGE_SECONDS,read_at))
                    for sku,title,amount,unit,url,listed_at,checked_at,raw in rows:
                        try:
                            photo = verified_photo(SOURCE,json.loads(raw))
                        except (TypeError, ValueError):
                            continue
                        listed = card_observed_time(listed_at)
                        if (photo is not None and photo['url'] == url and listed is not None and listed <= checked_at
                                and card_observed_time(photo['checked_at']) == checked_at):
                            found.setdefault((sku,title,amount,unit),[]).append((listed_at,photo))
        except (OSError, sqlite3.Error):
            return {}
        return found

    def reuse_category_checks(self, queue, read_at):
        from .perekrestok_labels import exact_identity

        checks = queue['photo_checks']
        pending = {sku:exact_identity(sku,queue['candidates'][sku],weighted=sku in queue['weighted_skus'])
                   for sku in queue['photo_candidates'] if sku not in checks}
        saved = self.lookup(list(dict.fromkeys(key for key in pending.values() if key)),read_at)
        for sku,key in pending.items():
            url,observed_at = queue['photo_candidates'][sku]
            for listed_at,photo in saved.get(key,()):
                if photo['url'] == url:
                    checks[sku] = photo | {'observed_at':observed_at,'evidence_listed_at':listed_at}
                    break

    def apply_offers(self, offers):
        read_at = time.time()
        identities = [offer_identity(offer) for offer in offers] if self.path.is_file() else [None]*len(offers)
        found = self.lookup(list(dict.fromkeys(key for key in identities if key)),read_at)
        return [apply_photo(offer,found.get(key,()),read_at)
                if key or (offer.source == SOURCE and offer.sales_channel == 'direct' and 'product_photo' in offer.metrics)
                else offer
                for offer,key in zip(offers,identities,strict=True)]


def apply_photo(offer, saved, read_at):
    binding = saved_photo(offer)
    urls = (binding or {}).get('images',[])
    current = (binding or {}).get('verification') or {}
    checked = card_observed_time(current.get('checked_at'))
    fresh = checked is not None and 0 <= read_at-checked <= PHOTO_MAX_AGE_SECONDS
    for listed_at, photo in saved:
        if urls and photo['url'] not in urls:
            continue
        if fresh and card_observed_time(photo['checked_at']) <= checked:
            return offer
        bound = photo_binding(offer,offer.catalog_product_id,offer.name,[photo['url'],*urls],listed_at)
        if bound is not None:
            return offer.model_copy(update={'metrics':offer.metrics | {
                'product_photo':bound | {'verification':photo}}})
    raw = offer.metrics.get('product_photo')
    if not fresh and isinstance(raw,dict) and 'verification' in raw:
        return offer.model_copy(update={'metrics':offer.metrics | {
            'product_photo':{key:value for key,value in raw.items() if key != 'verification'}}})
    return offer
