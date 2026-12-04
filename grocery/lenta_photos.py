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
        cutoff = read_at - PHOTO_MAX_AGE
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                for start in range(0,len(keys),100):
                    window = keys[start:start+100]
                    placeholders = ','.join('?' for _ in window)
                    rows = db.execute(f'''SELECT p.identity,p.sku,p.url,p.digest,p.checked,p.proof FROM photos p
                        WHERE p.identity IN ({placeholders}) AND p.checked BETWEEN ? AND ? AND p.listed<=p.checked
                        AND NOT EXISTS(SELECT 1 FROM photos q WHERE q.digest=p.digest AND q.sku!=p.sku
                          AND q.checked BETWEEN ? AND ?) ORDER BY p.checked DESC,p.url''',
                        (*window,cutoff,read_at,cutoff,read_at))
                    for key,sku,url,digest,checked,payload in rows:
                        try:
                            photo = verified_photo('lenta',json.loads(payload))
                        except (TypeError,ValueError):
                            continue
                        if (photo and photo['url']==url and photo['sha256']==digest and exact_photo_url(sku,url)
                                and card_observed_time(photo['checked_at']) == checked):
                            found.setdefault(key,[]).append(photo)
        except (OSError,sqlite3.Error):
            return {}
        return found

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
        photo = next((proof for proof in proofs if proof['url'] in urls),None)
        if photo == raw.get('verification'):
            return offer
        updated = {key:value for key,value in raw.items() if key != 'verification'}
        if photo:
            updated['verification'] = photo
        return offer.model_copy(update={'metrics':offer.metrics | {'product_photo':updated}})


async def audit_lenta_photos(engine, offers):
    store = LentaPhotos(engine.transport.runtime)
    queue = engine.catalog_queue
    pause = max(queue.source_retry_after('lenta'),queue.source_retry_after(PHOTO_PAUSE))
    report = {'status':'complete','retailer_requests':0,'items':{}}
    if pause > time.time():
        return report | {'status':'backoff','retry_after':pause}

    try:
        async with asyncio.timeout(30):
            for offer in store.apply_offers(offers):
                sku = offer.id
                binding = saved_photo(offer) or {}
                if photo := binding.get('verification'):
                    report['items'][sku] = {'state':'reused','photo':photo}
                    continue
                if not any(exact_photo_url(sku,url) for url in binding.get('images',())):
                    report['items'][sku] = {'state':'photo_url_unverified'}
                    continue
                try:
                    report['retailer_requests'] += 1
                    response = await engine.transport.http.get(f'{BASE}/catalog/v1/items/{sku}',
                        params={'stores':offer.store.id,'channel':CHANNEL,'retailBrand':'lo'},follow_redirects=False)
                    if 'Retry-After' in response.headers:
                        raise httpx.HTTPStatusError('Lenta requested a pause',request=response.request,response=response)
                    if response.status_code == 404:
                        report['items'][sku] = {'state':'card_not_found'}
                        continue
                    response.raise_for_status()
                    raw = response.json()
                    if not exact_variant(raw,offer):
                        report['items'][sku] = {'state':'context_unverified'}
                        continue
                    current = set(binding['images'])
                    url = next((url for url in product_images(raw)
                                if exact_photo_url(sku,url) and url in current),None)
                    if url is None:
                        report['items'][sku] = {'state':'photo_set_changed'}
                        continue
                    listed_at = now()
                    report['retailer_requests'] += 1
                    photo = await verify_photo(engine.transport.http,'lenta',url)
                    if photo['state'] == 'working' and not store.record(offer,photo,listed_at):
                        photo = {'state':'proof_unverified'}
                    report['items'][sku] = {'state':photo['state'],'photo':photo}
                except httpx.HTTPStatusError as error:
                    status = error.response.status_code
                    if status in ACCESS_STOPS or 'Retry-After' in error.response.headers:
                        reason, evidence = category_http_failure(error,'photo_audit_unavailable')
                        retry_after = max(time.time()+CURSOR_FAILURE_COOLDOWN,
                                          evidence['read_failure'].get('retry_after',0))
                        blocked = 'lenta' if error.request.url.host == 'integration.api.lenta.com' else PHOTO_PAUSE
                        queue.pause_source(blocked,retry_after)
                        report['items'][sku] = {'state':'access_refused','http_status':status}
                        report.update(status=reason,retry_after=retry_after)
                        break
                    report['items'][sku] = {'state':'read_unverified','http_status':status}
                except (httpx.RequestError,ValueError):
                    report['items'][sku] = {'state':'read_unverified'}
                except (OSError,sqlite3.Error):
                    report['items'][sku] = {'state':'evidence_write_failed'}
    except (TimeoutError,BudgetExceeded):
        report['status'] = 'budget_exhausted'

    # A shared placeholder cannot prove the identity of either variant.
    for offer in store.apply_offers(offers):
        item = report['items'].get(offer.id)
        if item and item['state'] in {'working','reused'} and not (saved_photo(offer) or {}).get('verification'):
            report['items'][offer.id] = {'state':'proof_conflict'}
    return report
