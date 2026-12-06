"""Independent image checks for exact Lenta pickup variants."""
import asyncio
from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

import httpx

from .budget import BudgetExceeded
from .catalog_progress import card_observed_time
from .catalog_queue import CURSOR_FAILURE_COOLDOWN
from .lenta import (ACCESS_STOPS, BASE, CHANNEL, PICKUP_CHANNEL, pickup_availability,
                    pickup_availability_metric, product_images)
from .magnolia import category_http_failure
from .market import canonical_text
from .models import Store, now
from .normalize import amount_from_name, assorted_product, clean
from .product_media import image_url, photo_binding, saved_photo, verified_photo, verify_photo
from .ranking import normalized_address


PHOTO_MAX_AGE = 30 * 24 * 3600
PHOTO_PAUSE = 'lenta_photo'
CATEGORY_GALLERY_EVIDENCE = 'lenta_exact_category_gallery'
MAX_AUDIT_ITEMS = 4
MAX_GALLERY_ITEMS = 2
MAX_GALLERY_PHOTOS = 3


@dataclass(frozen=True)
class PhotoTarget:
    store: Store
    id: str
    name: str
    price_basis: str
    amount: float | None
    amount_unit: str
    images: tuple[str, ...] | None
    listing_time: float | None = None

    def identity(self):
        if (not self.store.id.isascii() or not self.store.id.isdecimal()
                or not self.id.isascii() or not self.id.isdecimal() or assorted_product(self.name)):
            return None
        title = canonical_text(self.name)
        address = normalized_address(self.store.address)
        if not title or not address:
            return None
        package = (self.amount, self.amount_unit)
        if self.price_basis == 'kg' and package == (None, 'unknown'):
            return json.dumps([self.store.id, address, self.id, title, 'kg'])
        if (self.price_basis == 'package' and self.amount and self.amount_unit in {'g','ml','piece'}
                and amount_from_name(self.name) == package):
            if self.amount_unit == 'piece':
                package = (int(self.amount), self.amount_unit)
            return json.dumps([self.store.id, address, self.id, title, 'package', *package])
        return None

    def relevant_proofs(self, proofs, *, card_images=None):
        if card_images is not None:
            proofs = [proof for proof in proofs if proof['url'] in card_images]
        if self.images is not None:
            return [proof for proof in proofs if proof['url'] in self.images]
        if self.listing_time is None:
            return []
        # Older category rows didn't store image URLs. Require a later
        # address-bound card check of this exact variant.
        return [proof for proof in proofs if (card_observed_time(proof['checked_at']) or 0) >= self.listing_time]

    def matching_shared_proofs(self, proofs, card_images=None):
        # A CDN URL is reusable only when this branch's exact card links it.
        urls = set(card_images or ())
        if self.images is not None:
            urls.intersection_update(self.images)
        return [proof for proof in proofs if proof['url'] in urls]


def offer_target(offer):
    if (offer.source != 'lenta' or offer.sales_channel != PICKUP_CHANNEL or not offer.store_context_verified
            or offer.fulfillment != 'pickup' or not offer.store or offer.catalog_product_id != offer.id):
        return None
    binding = saved_photo(offer)
    urls = tuple(binding['images']) if binding else None
    return PhotoTarget(offer.store, offer.id, offer.name, offer.price_basis, offer.amount, offer.amount_unit,
                       urls, card_observed_time(offer.observed_at))


def photo_identity(offer):
    target = offer_target(offer)
    return target.identity() if target else None


def stored_photo_identities(keys):
    """Include older keys generated from Offer.amount, which is always a float."""
    stored = {}
    for key in keys:
        stored.setdefault(key, []).append(key)
        parts = json.loads(key)
        if parts[-1] == 'piece':
            parts[-2] = float(parts[-2]) if isinstance(parts[-2], int) else int(parts[-2])
            stored.setdefault(json.dumps(parts), []).append(key)
    return stored


def exact_photo_url(sku, url):
    if not image_url('lenta', url):
        return False
    return urlsplit(url).path.partition('/photo/')[2].startswith(f'{sku}/')


def exact_variant(raw, offer):
    if (not isinstance(raw,dict) or str(raw.get('id')) != offer.id or str(raw.get('storeId')) != offer.store.id
            or not isinstance(raw.get('name'),str) or canonical_text(clean(raw['name'])) != canonical_text(clean(offer.name))):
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
        target = offer_target(offer)
        return bool(target and self.record_target(target, photo, listed_at, target.images))

    def record_target(self, target, photo, listed_at, selected_urls):
        key = target.identity()
        proof = verified_photo('lenta',photo)
        if (not key or not proof or not exact_photo_url(target.id,proof['url'])
                or proof['url'] not in selected_urls
                or target.images is not None and proof['url'] not in target.images):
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
            db.execute('CREATE INDEX IF NOT EXISTS photo_skus ON photos(sku,checked)')
            db.execute('''INSERT INTO photos VALUES(?,?,?,?,?,?,?) ON CONFLICT(identity,url) DO UPDATE SET
                digest=excluded.digest, listed=excluded.listed, checked=excluded.checked, proof=excluded.proof
                WHERE excluded.checked>photos.checked''',
                (key,proof['url'],target.id,proof['sha256'],listed,checked,json.dumps(proof)))
        return True

    def lookup(self, keys, read_at):
        found = {}
        seen = set()
        if not keys or not self.path.is_file():
            return found
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                for start in range(0,len(keys),100):
                    window = stored_photo_identities(keys[start:start+100])
                    for stored, photo in self._read_photos(
                            db,'p.identity IN (SELECT value FROM json_each(?))',(json.dumps(list(window)),),read_at):
                        for key in window[stored]:
                            anchor = (key, photo['url'])
                            if anchor not in seen:
                                seen.add(anchor)
                                found.setdefault(key,[]).append(photo)
        except (OSError,sqlite3.Error):
            return {}
        return found

    def lookup_other_branches(self, keys, read_at):
        return {key:[photo for _,photo in entries] for key,entries in self.photo_donors(keys,read_at).items()}

    def photo_donors(self, keys, read_at):
        if not keys or not self.path.is_file():
            return {}
        variants = {}
        for key in keys:
            parts = json.loads(key)
            variants.setdefault(tuple(parts[2:]),[]).append((parts[0],key))
        skus = sorted({variant[0] for variant in variants})
        found = {}
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                for start in range(0,len(skus),100):
                    window = skus[start:start+100]
                    sql = 'p.sku IN (SELECT value FROM json_each(?))'
                    for donor, photo in self._read_photos(db,sql,(json.dumps(window),),read_at):
                        parts = json.loads(donor)
                        for store_id,key in variants.get(tuple(parts[2:]),()):
                            if parts[0] != store_id:
                                found.setdefault(key,[]).append((donor,photo))
        except (OSError,ValueError,TypeError,sqlite3.Error):
            return {}
        return found

    def conflicting_urls(self, keys, read_at):
        if not keys or not self.path.is_file():
            return {}
        found = {}
        cutoff = read_at - PHOTO_MAX_AGE
        identities = stored_photo_identities(keys)
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                rows = db.execute('''SELECT p.identity,p.url FROM photos p
                    WHERE p.identity IN (SELECT value FROM json_each(?))
                    AND p.checked BETWEEN ? AND ? AND p.listed<=p.checked
                    AND EXISTS(SELECT 1 FROM photos q WHERE q.digest=p.digest AND q.sku!=p.sku
                      AND q.checked BETWEEN ? AND ?)''',
                    (json.dumps(list(identities)),cutoff,read_at,cutoff,read_at))
                for stored,url in rows:
                    for key in identities[stored]:
                        found.setdefault(key,set()).add(url)
        except (OSError,sqlite3.Error):
            return {}
        return found

    @staticmethod
    def _read_photos(db, predicate, parameters, read_at):
        cutoff = read_at - PHOTO_MAX_AGE
        rows = db.execute(f'''SELECT p.identity,p.sku,p.url,p.digest,p.checked,p.proof FROM photos p
            WHERE {predicate} AND p.checked BETWEEN ? AND ? AND p.listed<=p.checked
            AND NOT EXISTS(SELECT 1 FROM photos newer
              WHERE newer.sku=p.sku AND newer.url=p.url AND newer.identity!=p.identity
              AND newer.checked BETWEEN p.checked AND ?
              AND json_extract(p.identity,'$[6]')='piece'
              AND json_extract(newer.identity,'$[5]')=json_extract(p.identity,'$[5]')
              AND json_remove(newer.identity,'$[5]')=json_remove(p.identity,'$[5]')
              AND (newer.checked>p.checked OR newer.digest!=p.digest))
            AND NOT EXISTS(SELECT 1 FROM photos q WHERE q.digest=p.digest AND q.sku!=p.sku
              AND q.checked BETWEEN ? AND ?) ORDER BY p.checked DESC,p.url''',
            (*parameters,cutoff,read_at,read_at,cutoff,read_at))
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
        latest = {}
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                for key, photo in self._read_photos(db, 'p.sku=? AND p.url=?', (sku,photo_url), time.time()):
                    try:
                        identity = json.loads(key)
                    except (TypeError,ValueError):
                        continue
                    if isinstance(identity,list) and len(identity)>=5 and identity[0]==store_id and identity[2]==sku:
                        latest.setdefault(tuple(identity),(key,photo))
        except (OSError,sqlite3.Error):
            return None
        matches = [(key,photo) for key,photo in latest.values() if photo['sha256']==sha256]
        return matches[0] if len(matches)==1 else None

    def record_category_card(self, target, card, observed_at):
        stamp = card_observed_time(observed_at)
        identity = target.identity()
        if (not identity or target.listing_time is None or stamp is None
                or not target.listing_time <= stamp <= time.time() or not exact_variant(card,target)):
            return
        data = pickup_availability(card) | {'observed_at':observed_at,
            'images':[url for url in product_images(card) if exact_photo_url(target.id,url)]}
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS category_cards(
                identity TEXT PRIMARY KEY, observed REAL NOT NULL, data TEXT NOT NULL)''')
            db.execute('''INSERT INTO category_cards VALUES(?,?,?) ON CONFLICT(identity) DO UPDATE SET
                observed=excluded.observed,data=excluded.data WHERE excluded.observed>category_cards.observed''',
                (identity,stamp,json.dumps(data)))

    def category_cards(self, keys, clock):
        found = {}
        if not keys or not self.path.is_file():
            return found
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='category_cards'").fetchone()
                if not exists:
                    return found
                for start in range(0,len(keys),100):
                    window = stored_photo_identities(keys[start:start+100])
                    sql = """SELECT identity,data FROM category_cards
                             WHERE identity IN (SELECT value FROM json_each(?)) AND observed<=?
                             ORDER BY observed DESC"""
                    for stored,data in db.execute(sql,(json.dumps(list(window)),clock)):
                        card = json.loads(data)
                        for key in window[stored]:
                            found.setdefault(key,card)
        except (OSError,ValueError,sqlite3.Error):
            return {}
        return found

    def record_category_failures(self, keys, clock):
        if not keys:
            return
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS category_photo_failures(
                identity TEXT PRIMARY KEY, observed REAL NOT NULL)''')
            db.executemany('''INSERT INTO category_photo_failures VALUES(?,?) ON CONFLICT(identity) DO UPDATE SET
                observed=excluded.observed WHERE excluded.observed>category_photo_failures.observed''',
                [(key,clock) for key in keys])

    def category_failures(self, keys, clock, max_age):
        found = {}
        if not keys or not self.path.is_file():
            return found
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='category_photo_failures'").fetchone()
                if not exists:
                    return found
                for start in range(0,len(keys),100):
                    window = stored_photo_identities(keys[start:start+100])
                    sql = """SELECT identity,observed FROM category_photo_failures
                             WHERE identity IN (SELECT value FROM json_each(?)) AND observed BETWEEN ? AND ?
                             ORDER BY observed DESC"""
                    for stored,stamp in db.execute(sql,(json.dumps(list(window)),clock-max_age,clock)):
                        for key in window[stored]:
                            found.setdefault(key,stamp)
        except (OSError,ValueError,sqlite3.Error):
            return {}
        return found

    def apply_offers(self, offers):
        offers = [self.without_projected_gallery(offer) for offer in offers]
        targets = [offer_target(offer) for offer in offers]
        keys = [target.identity() if target else None for target in targets]
        clock = time.time()
        identities = list(dict.fromkeys(key for key in keys if key))
        found = self.lookup(identities,clock)
        need_shared = {
            key for target,key in zip(targets,keys,strict=True)
            if key and target.images and not target.relevant_proofs(found.get(key,()))
        }
        cards = self.category_cards(identities,clock)
        shared = self.lookup_other_branches([key for key in sorted(need_shared) if cards.get(key,{}).get('images')],clock)
        result = []
        for offer,target,key in zip(offers,targets,keys,strict=True):
            proofs = found.get(key,())
            if card := cards.get(key):
                listed = target.listing_time
                checked = card_observed_time(card.get('observed_at'))
                if listed is not None and checked is not None and listed <= checked:
                    if key in shared:
                        borrowed = target.matching_shared_proofs(shared[key],card['images'])
                        proofs = [*borrowed,*proofs]
                    offer = self.apply_pickup_availability(offer,card,checked)
                    if target.images is None:
                        offer = self.apply_category_gallery(offer,target,card,proofs)
            result.append(self.apply_photo(offer,proofs))
        return result

    @staticmethod
    def without_projected_gallery(offer):
        photo = offer.metrics.get('product_photo')
        if (offer.source!='lenta' or not isinstance(photo,dict)
                or photo.get('evidence')!=CATEGORY_GALLERY_EVIDENCE):
            return offer
        metrics = offer.metrics.copy()
        metrics.pop('product_photo',None)
        return offer.model_copy(update={'metrics':metrics})

    @staticmethod
    def apply_category_gallery(offer, target, card, proofs):
        images = [url for url in card.get('images',()) if exact_photo_url(target.id,url)]
        verified = {proof['url'] for proof in target.relevant_proofs(proofs,card_images=images)}
        ordered = [url for url in images if url in verified]
        if not ordered:
            return offer
        ordered.extend(url for url in images if url not in verified)
        binding = photo_binding(offer,target.id,target.name,ordered,card['observed_at'])
        if binding is None:
            return offer
        binding['evidence'] = CATEGORY_GALLERY_EVIDENCE
        return offer.model_copy(update={'metrics':offer.metrics | {'product_photo':binding}})

    @staticmethod
    def apply_pickup_availability(offer, card, checked):
        metrics = offer.metrics.copy()
        previous = metrics.get('catalog_availability') or {}
        if checked <= (card_observed_time(previous.get('observed_at')) or 0):
            return offer
        if availability := pickup_availability_metric(offer,card,card['observed_at']):
            metrics['catalog_availability'] = availability
        else:
            metrics.pop('catalog_availability',None)
        return offer.model_copy(update={'metrics':metrics}) if metrics != offer.metrics else offer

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
        updated = {key:value for key,value in raw.items() if key != 'verification'}
        if photo:
            updated['verification'] = photo
            primary = photo['url']
            updated['images'] = [primary,*[url for url in urls if url!=primary]]
        if updated == raw:
            return offer
        return offer.model_copy(update={'metrics':offer.metrics | {'product_photo':updated}})


async def audit_lenta_photos(engine, offers, *, gallery=False):
    targets = [offer_target(offer) for offer in offers]
    if not all(targets):
        raise ValueError('Выберите точные товары самовывоза «Ленты».')
    return await audit_photo_targets(engine,targets,gallery=gallery)


async def audit_photo_targets(engine, targets, *, gallery=False, record_cards=False, refresh_pickup=False):
    if refresh_pickup and (gallery or not record_cards or len(targets)!=1):
        raise ValueError('Для проверки самовывоза нужен один адресный артикул.')
    if gallery and len(targets)>MAX_GALLERY_ITEMS:
        raise ValueError('Для проверки галереи выберите не более двух товаров.')
    store = LentaPhotos(engine.transport.runtime)
    queue = engine.catalog_queue
    pause = max(queue.source_retry_after('lenta'),queue.source_retry_after(PHOTO_PAUSE))
    items = {}
    report = {'status':'complete','retailer_requests':0,'items':items}
    if pause > time.time():
        return report | {'status':'backoff','retry_after':pause}

    identities = [target.identity() for target in targets]
    keys = list(dict.fromkeys(key for key in identities if key))
    clock = time.time()
    saved = store.lookup(keys,clock)
    conflicts = store.conflicting_urls(keys,clock) if gallery else {}
    cards = store.category_cards(keys,clock) if record_cards else {}
    shared = store.lookup_other_branches(keys,clock) if record_cards else {}
    item = {}
    try:
        async with asyncio.timeout(30):
            for target, identity in zip(targets,identities,strict=True):
                sku = target.id
                candidates = [url for url in (target.images or ()) if exact_photo_url(sku,url)]
                card = cards.get(identity,{})
                previous = {photo['url']:photo for photo in target.relevant_proofs(saved.get(identity,()),
                                                                                   card_images=card.get('images'))}
                reusable = shared.get(identity,())
                borrowed = {photo['url']:photo for photo in target.matching_shared_proofs(reusable,card.get('images'))}
                card_time = card_observed_time(card.get('observed_at'))
                need_card = record_cards and (refresh_pickup or card_time is None
                                              or card_time < (target.listing_time or 0))
                item = {}
                if gallery:
                    disputed = conflicts.get(identity,set()) - previous.keys()
                    item.update(candidate_count=len(candidates),
                                photos=[previous[url] for url in candidates if url in previous])
                    items[sku] = item
                    if candidates and all(url in previous or url in disputed for url in candidates):
                        if len(item['photos'])==len(candidates):
                            item['state'] = 'reused'
                        else:
                            item['state'] = 'partial' if item['photos'] else 'proof_conflict'
                        continue
                elif not need_card:
                    matches = previous or borrowed
                    if matches:
                        photo = next((matches[url] for url in candidates if url in matches),None)
                        items[sku] = {'state':'reused','photo':photo or next(iter(matches.values()))}
                        if not previous:
                            items[sku]['reused_photo_from_other_branch'] = True
                        continue
                if not identity or not candidates and target.images is not None and not need_card:
                    items[sku] = item | {'state':'photo_url_unverified'}
                    continue
                try:
                    report['retailer_requests'] += 1
                    response = await engine.transport.http.get(f'{BASE}/catalog/v1/items/{sku}',
                        params={'stores':target.store.id,'channel':CHANNEL,'retailBrand':'lo'},follow_redirects=False)
                    if 'Retry-After' in response.headers:
                        raise httpx.HTTPStatusError('Lenta requested a pause',request=response.request,response=response)
                    if response.status_code == 404:
                        if gallery:
                            item['photos'] = []
                        items[sku] = item | {'state':'card_not_found'}
                        continue
                    response.raise_for_status()
                    raw = response.json()
                    if not exact_variant(raw,target):
                        if gallery:
                            item['photos'] = []
                        items[sku] = item | {'state':'context_unverified'}
                        continue
                    listed_at = now()
                    if refresh_pickup:
                        availability = pickup_availability(raw)['published_availability']
                        if availability == 'unknown':
                            items[sku] = {'state':'pickup_unconfirmed'}
                        else:
                            store.record_category_card(target,raw,listed_at)
                            items[sku] = {'state':availability,'observed_at':listed_at}
                        continue
                    if record_cards:
                        store.record_category_card(target,raw,listed_at)
                    detail_images = [url for url in product_images(raw) if url]
                    detail_urls = [url for url in detail_images if exact_photo_url(sku,url)]
                    if not detail_urls:
                        if gallery:
                            item['photos'] = []
                        state = 'photo_url_unverified' if detail_images else 'photo_not_published'
                        items[sku] = item | {'state':state}
                        continue
                    if target.images is None:
                        candidates = detail_urls
                    if gallery:
                        urls = [url for url in candidates if url in detail_urls]
                        item['photos'] = [previous[url] for url in urls if url in previous]
                        pending = [url for url in urls if url not in previous and url not in disputed][:MAX_GALLERY_PHOTOS]
                    else:
                        urls = [url for url in detail_urls if url in candidates][:1]
                        pending = [url for url in urls if url not in previous]
                    if not urls:
                        items[sku] = item | {'state':'photo_set_changed'}
                        continue
                    if not gallery and not pending:
                        items[sku] = {'state':'reused','photo':previous[urls[0]]}
                    for url in pending:
                        borrowed = {photo['url']:photo for photo in target.matching_shared_proofs(reusable,detail_urls)}
                        if not gallery and url in borrowed:
                            items[sku] = {'state':'reused','photo':borrowed[url],'reused_photo_from_other_branch':True}
                            continue
                        report['retailer_requests'] += 1
                        photo = await verify_photo(engine.transport.http,'lenta',url)
                        if photo['state'] == 'working' and not store.record_target(target,photo,listed_at,urls):
                            photo = {'state':'proof_unverified'}
                        if gallery:
                            if photo['state']=='working':
                                item['photos'].append(photo)
                        else:
                            items[sku] = {'state':photo['state'],'photo':photo}
                    if gallery:
                        count = len(item['photos'])
                        item['state'] = ('working' if count==len(candidates)
                                         else 'partial' if count else 'proof_conflict' if disputed else 'read_unverified')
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
    checked_at = time.time()
    current_proofs = store.lookup(keys,checked_at)
    if any(item.get('reused_photo_from_other_branch') for item in items.values()):
        shared = store.lookup_other_branches(keys,checked_at)
        cards = store.category_cards(keys,checked_at)
    for target, identity in zip(targets,identities,strict=True):
        if not (item := items.get(target.id)):
            continue
        proofs = current_proofs.get(identity,())
        if item.get('reused_photo_from_other_branch'):
            proofs = target.matching_shared_proofs(shared.get(identity,()),cards.get(identity,{}).get('images'))
        if gallery:
            reported = {photo['url']:photo for photo in item['photos'] if photo in proofs}
            urls = target.images or ()
            item['photos'] = [reported[url] for url in urls if url in reported]
            if item['state'] in {'working','reused','partial'} and len(item['photos'])<item['candidate_count']:
                item['state'] = 'partial' if item['photos'] else 'proof_conflict'
        elif item['state'] in {'working','reused'} and item['photo'] not in proofs:
            items[target.id] = {'state':'proof_conflict'}
    return report
