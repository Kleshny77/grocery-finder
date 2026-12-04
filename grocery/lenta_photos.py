"""Independent image checks for exact Lenta pickup variants."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

import httpx

from .budget import BudgetExceeded
from .catalog_progress import card_observed_time
from .catalog_queue import CURSOR_FAILURE_COOLDOWN
from .lenta import ACCESS_STOPS, BASE, CHANNEL, PICKUP_CHANNEL, product_images
from .magnolia import category_http_failure
from .market import canonical_text
from .models import now
from .normalize import amount_from_name, assorted_product
from .product_media import image_url, saved_photo, verified_photo, verify_photo
from .ranking import normalized_address


PHOTO_MAX_AGE = 30 * 24 * 3600
PHOTO_PAUSE = 'lenta_photo'
MAX_AUDIT_ITEMS = 4
MAX_GALLERY_ITEMS = 2
MAX_GALLERY_PHOTOS = 3


def photo_identity(offer):
    if (offer.source != 'lenta' or offer.sales_channel != PICKUP_CHANNEL or not offer.store_context_verified
            or offer.fulfillment != 'pickup' or not offer.store or not offer.store.id.isascii()
            or not offer.store.id.isdecimal() or not offer.id.isascii() or not offer.id.isdecimal()
            or offer.catalog_product_id != offer.id or assorted_product(offer.name)):
        return None
    title = canonical_text(offer.name)
    address = normalized_address(offer.store.address)
    package = (offer.amount, offer.amount_unit)
    if not title or not address:
        return None
    if offer.price_basis == 'kg' and package == (None, 'unknown'):
        return json.dumps([offer.store.id, address, offer.id, title, 'kg'])
    if (offer.price_basis == 'package' and offer.amount and offer.amount_unit in {'g','ml','piece'}
            and amount_from_name(offer.name) == package):
        return json.dumps([offer.store.id, address, offer.id, title, 'package', *package])
    return None


def exact_photo_url(sku, url):
    if not image_url('lenta', url):
        return False
    return urlsplit(url).path.partition('/photo/')[2].startswith(f'{sku}/')


def exact_variant(raw, offer):
    if (not isinstance(raw,dict) or str(raw.get('id')) != offer.id or str(raw.get('storeId')) != offer.store.id
            or not isinstance(raw.get('name'),str) or canonical_text(raw['name']) != canonical_text(offer.name)):
        return False
    features = raw.get('features') or {}
    if not isinstance(features,dict):
        return False
    flags = {flag for flag in (raw.get('isWeight'), features.get('isWeight')) if type(flag) is bool}
    if offer.price_basis == 'kg':
        return flags == {True}
    return True not in flags and amount_from_name(raw['name']) == (offer.amount,offer.amount_unit)


class LentaPhotos:
    def __init__(self, runtime):
        self.path = Path(runtime) / 'lenta-photos.sqlite3'

    def record(self, offer, photo, listed_at):
        key = photo_identity(offer)
        proof = verified_photo('lenta',photo)
        binding = saved_photo(offer) or {}
        if (not key or not proof or not exact_photo_url(offer.id,proof['url'])
                or proof['url'] not in binding.get('images',())):
            return False
        checked = card_observed_time(proof['checked_at'])
        listed = card_observed_time(listed_at)
        if checked is None or listed is None or not listed <= checked <= time.time():
            return False
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS photos(
                identity TEXT NOT NULL, url TEXT NOT NULL, sku TEXT NOT NULL, digest TEXT NOT NULL,
                listed REAL NOT NULL, checked REAL NOT NULL, proof TEXT NOT NULL, PRIMARY KEY(identity,url))''')
            db.execute('CREATE INDEX IF NOT EXISTS photo_digests ON photos(digest,checked)')
            db.execute('''INSERT INTO photos VALUES(?,?,?,?,?,?,?) ON CONFLICT(identity,url) DO UPDATE SET
                digest=excluded.digest, listed=excluded.listed, checked=excluded.checked, proof=excluded.proof
                WHERE excluded.checked>photos.checked''',
                (key,proof['url'],offer.id,proof['sha256'],listed,checked,json.dumps(proof)))
        return True

    def lookup(self, keys, read_at):
        found = {}
        if not keys or not self.path.is_file():
            return found
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                for start in range(0,len(keys),100):
                    window = keys[start:start+100]
                    placeholders = ','.join('?' for _ in window)
                    for key, photo in self._read_photos(db, f'p.identity IN ({placeholders})', window, read_at):
                        found.setdefault(key,[]).append(photo)
        except (OSError,sqlite3.Error):
            return {}
        return found

    @staticmethod
    def _read_photos(db, predicate, parameters, read_at):
        cutoff = read_at - PHOTO_MAX_AGE
        rows = db.execute(f'''SELECT p.identity,p.sku,p.url,p.digest,p.checked,p.proof FROM photos p
            WHERE {predicate} AND p.checked BETWEEN ? AND ? AND p.listed<=p.checked
            AND NOT EXISTS(SELECT 1 FROM photos q WHERE q.digest=p.digest AND q.sku!=p.sku
              AND q.checked BETWEEN ? AND ?) ORDER BY p.checked DESC,p.url''',
            (*parameters,cutoff,read_at,cutoff,read_at))
        for key,sku,url,digest,checked,payload in rows:
            try:
                photo = verified_photo('lenta',json.loads(payload))
            except (TypeError,ValueError):
                continue
            if (photo and photo['url']==url and photo['sha256']==digest and exact_photo_url(sku,url)
                    and card_observed_time(photo['checked_at']) == checked):
                yield key, photo

    def label_photo(self, store_id, sku, photo_url, sha256):
        if not exact_photo_url(sku, photo_url) or not self.path.is_file():
            return None
        matches = []
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                for key, photo in self._read_photos(db, 'p.sku=? AND p.url=? AND p.digest=?',
                                                    (sku,photo_url,sha256), time.time()):
                    try:
                        identity = json.loads(key)
                    except (TypeError,ValueError):
                        continue
                    if isinstance(identity,list) and len(identity)>=5 and identity[0]==store_id and identity[2]==sku:
                        matches.append((key,photo))
        except (OSError,sqlite3.Error):
            return None
        return matches[0] if len(matches)==1 else None

    def apply_offers(self, offers):
        keys = [photo_identity(offer) for offer in offers]
        found = self.lookup(list(dict.fromkeys(key for key in keys if key)),time.time())
        return [self.apply_photo(offer,found.get(key,())) for offer,key in zip(offers,keys,strict=True)]

    @staticmethod
    def apply_photo(offer, proofs):
        if offer.source != 'lenta' or offer.sales_channel != PICKUP_CHANNEL:
            return offer
        raw = offer.metrics.get('product_photo')
        if not isinstance(raw,dict):
            return offer
        binding = saved_photo(offer)
        urls = (binding or {}).get('images',[])
        by_url = {proof['url']:proof for proof in proofs}
        photo = next((by_url[url] for url in urls if url in by_url),None)
        if photo == raw.get('verification'):
            return offer
        updated = {key:value for key,value in raw.items() if key != 'verification'}
        if photo:
            updated['verification'] = photo
        return offer.model_copy(update={'metrics':offer.metrics | {'product_photo':updated}})


async def audit_lenta_photos(engine, offers, *, gallery=False):
    if gallery and len(offers)>MAX_GALLERY_ITEMS:
        raise ValueError('Для проверки галереи выберите не более двух товаров.')
    store = LentaPhotos(engine.transport.runtime)
    queue = engine.catalog_queue
    pause = max(queue.source_retry_after('lenta'),queue.source_retry_after(PHOTO_PAUSE))
    items = {}
    report = {'status':'complete','retailer_requests':0,'items':items}
    if pause > time.time():
        return report | {'status':'backoff','retry_after':pause}

    identities = [photo_identity(offer) for offer in offers]
    saved = store.lookup(list(dict.fromkeys(key for key in identities if key)),time.time())
    item = {}
    try:
        async with asyncio.timeout(30):
            for offer, identity in zip(offers,identities,strict=True):
                sku = offer.id
                candidates = [url for url in (saved_photo(offer) or {}).get('images',()) if exact_photo_url(sku,url)]
                previous = {photo['url']:photo for photo in saved.get(identity,())}
                item = {}
                if gallery:
                    candidates = candidates[:MAX_GALLERY_PHOTOS]
                    item.update(candidate_count=len(candidates),
                                photos=[previous[url] for url in candidates if url in previous])
                    items[sku] = item
                    if candidates and len(item['photos'])==len(candidates):
                        item['state'] = 'reused'
                        continue
                elif photo := next((previous[url] for url in candidates if url in previous),None):
                    items[sku] = {'state':'reused','photo':photo}
                    continue
                if not candidates:
                    items[sku] = item | {'state':'photo_url_unverified'}
                    continue
                try:
                    report['retailer_requests'] += 1
                    response = await engine.transport.http.get(f'{BASE}/catalog/v1/items/{sku}',
                        params={'stores':offer.store.id,'channel':CHANNEL,'retailBrand':'lo'},follow_redirects=False)
                    if 'Retry-After' in response.headers:
                        raise httpx.HTTPStatusError('Lenta requested a pause',request=response.request,response=response)
                    if response.status_code == 404:
                        if gallery:
                            item['photos'] = []
                        items[sku] = item | {'state':'card_not_found'}
                        continue
                    response.raise_for_status()
                    raw = response.json()
                    if not exact_variant(raw,offer):
                        if gallery:
                            item['photos'] = []
                        items[sku] = item | {'state':'context_unverified'}
                        continue
                    detail_urls = [url for url in product_images(raw) if exact_photo_url(sku,url)]
                    if gallery:
                        urls = [url for url in candidates if url in detail_urls]
                        item['photos'] = [previous[url] for url in urls if url in previous]
                        pending = [url for url in urls if url not in previous]
                    else:
                        pending = [url for url in detail_urls if url in candidates][:1]
                        urls = pending
                    if not urls:
                        items[sku] = item | {'state':'photo_set_changed'}
                        continue
                    listed_at = now()
                    for url in pending:
                        report['retailer_requests'] += 1
                        photo = await verify_photo(engine.transport.http,'lenta',url)
                        if photo['state'] == 'working' and not store.record(offer,photo,listed_at):
                            photo = {'state':'proof_unverified'}
                        if gallery:
                            if photo['state']=='working':
                                item['photos'].append(photo)
                        else:
                            items[sku] = {'state':photo['state'],'photo':photo}
                    if gallery:
                        count = len(item['photos'])
                        item['state'] = ('working' if count==len(candidates)
                                         else 'partial' if count else 'read_unverified')
                except httpx.HTTPStatusError as error:
                    status = error.response.status_code
                    if status in ACCESS_STOPS or 'Retry-After' in error.response.headers:
                        reason, evidence = category_http_failure(error,'photo_audit_unavailable')
                        retry_after = max(time.time()+CURSOR_FAILURE_COOLDOWN,
                                          evidence['read_failure'].get('retry_after',0))
                        blocked = 'lenta' if error.request.url.host == 'integration.api.lenta.com' else PHOTO_PAUSE
                        queue.pause_source(blocked,retry_after)
                        items[sku] = item | {'state':'access_refused','http_status':status}
                        report.update(status=reason,retry_after=retry_after)
                        break
                    items[sku] = item | {'state':'read_unverified','http_status':status}
                except (httpx.RequestError,ValueError):
                    items[sku] = item | {'state':'read_unverified'}
                except (OSError,sqlite3.Error):
                    items[sku] = item | {'state':'evidence_write_failed'}
    except (TimeoutError,BudgetExceeded):
        report['status'] = 'budget_exhausted'
        if gallery and 'state' not in item:
            item['state'] = 'partial' if item.get('photos') else 'budget_exhausted'

    # A shared placeholder cannot prove the identity of either variant.
    current_proofs = store.lookup(list(dict.fromkeys(key for key in identities if key)),time.time())
    for offer, identity in zip(offers,identities,strict=True):
        if not (item := items.get(offer.id)):
            continue
        proofs = current_proofs.get(identity,())
        if gallery:
            reported = {photo['url']:photo for photo in item['photos'] if photo in proofs}
            urls = (saved_photo(offer) or {}).get('images',())
            item['photos'] = [reported[url] for url in urls if url in reported]
            if item['state'] in {'working','reused','partial'} and len(item['photos'])<item['candidate_count']:
                item['state'] = 'partial' if item['photos'] else 'proof_conflict'
        elif item['state'] in {'working','reused'} and item['photo'] not in proofs:
            items[offer.id] = {'state':'proof_conflict'}
    return report
