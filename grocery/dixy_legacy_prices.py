"""Recover address prices from accepted native batches saved by older workers."""
from collections import defaultdict
from contextlib import closing
import json
import math
import sqlite3
import time
from urllib.parse import urlencode

from pydantic import ValidationError

from .catalog_progress import card_observed_time, pass_key
from .dixy import AJAX, BASE, SUGGESTIONS, article_code, linked_article, same_address
from .dixy_field_store import offer_key
from .dixy_progress import ANCHOR_SCOPE, PRICE_CONTEXT
from .models import Offer
from .product_media import saved_photo


CHANNEL = 'dixy_web_store'
MIGRATION = 'dixy_legacy_native_prices_v1'
PRICE_FIELDS = {'id', 'name', 'url', 'amount', 'amount_unit', 'sales_channel', 'price_rub',
                'regular_price_rub', 'price_basis', 'requires_loyalty', 'observed_at',
                'price_context_method'}


def same_store(first, second):
    return (first['id'] == second['id'] and same_address(first.get('address'), second.get('address'))
            and all(first.get(key) is not None and first[key] == second.get(key)
                    for key in ('latitude', 'longitude')))


def legacy_observations(depth, offers):
    store = depth['store']
    exact_requests = {SUGGESTIONS + '?' + urlencode({'block': 'quickSearch', 'searchQuery': sku}): sku
                      for sku in depth['ids']}
    for raw in offers:
        # Older native offers have no explicit audience or article metadata.
        # Retain the original catalog quote, its documented terms and its exact request.
        if (raw.get('source') != 'dixy' or 'price_audience' in raw or raw.get('catalog_product_id') is not None
                or raw.get('price_basis') != 'package' or type(raw.get('price_rub')) not in (int, float)):
            continue
        try:
            offer = Offer.model_validate(raw)
        except ValidationError:
            continue
        urls = set(offer.evidence_urls)
        requested = urls & exact_requests.keys()
        observed = card_observed_time(raw.get('observed_at'))
        if (len(requested) != 1 or not {AJAX, BASE + '/ajax/stores-json.php'} <= urls
                or (offer.sales_channel, offer.price_context_method) != PRICE_CONTEXT[CHANNEL]
                or offer.fulfillment != 'pickup' or not offer.store_context_verified or offer.store is None
                or not same_store(store, offer.store.model_dump())
                or offer.cache_hit or offer.price_is_reference_only or not math.isfinite(offer.price_rub)
                or offer.quantity_promotion is not None or offer.applied_min_quantity is not None
                or offer.bank_price_rub is not None or observed is None
                or not 0 <= depth['observed_at'] - observed <= 300):
            continue
        sku = exact_requests[requested.pop()]
        if linked_article({'url': offer.url}) != article_code(sku) or not offer.id.isascii() or not offer.id.isdigit():
            continue
        price = offer.model_dump(include=PRICE_FIELDS, mode='json', exclude_none=True)
        price['legacy_address_quote'] = True
        card = None
        if offer_key(offer):
            binding = saved_photo(offer)
            card = {'sku': sku, 'product_id': offer.id, 'exact_name': offer.name, 'url': offer.url,
                    'store_id': store['id'], 'store_address': store['address'], 'observed_at': offer.observed_at}
            if binding and binding['observed_at'] == offer.observed_at:
                card['photo_candidates'] = binding['images'][:2]
        yield sku, price, card


def recover(progress_path, queue_path):
    with closing(sqlite3.connect(progress_path)) as progress, progress:
        if progress.execute('SELECT 1 FROM catalog_migrations WHERE name=?',(MIGRATION,)).fetchone():
            return True
        progress.execute('BEGIN IMMEDIATE')
        if progress.execute('SELECT 1 FROM catalog_migrations WHERE name=?',(MIGRATION,)).fetchone():
            return True
        with closing(sqlite3.connect(queue_path.resolve().as_uri()+'?mode=ro', uri=True)) as queue:
            batches = queue.execute('''SELECT id, depth, offers, depth_done FROM catalog_batches
                WHERE json_extract(depth,'$.source')='dixy'
                  AND json_extract(depth,'$.channel')=?
                  AND json_extract(depth,'$.scope')=?
                  AND json_type(depth,'$.sku_prices') IS NULL
                  AND json_array_length(offers)>0''',(CHANNEL,ANCHOR_SCOPE)).fetchall()
        if any(not applied for _, _, _, applied in batches):
            return False
        rows, candidates = {}, defaultdict(list)
        now = time.time()
        for batch, payload, offers, _ in batches:
            if not progress.execute('SELECT 1 FROM page_receipts WHERE id=?',(batch,)).fetchone():
                continue
            depth = json.loads(payload)
            if not depth.get('pages_read') or depth.get('pass_context') is not None:
                continue
            store, stamp = depth['store'], depth['observed_at']
            key = pass_key('dixy',store['id'],CHANNEL,depth['query'])
            if key not in rows:
                saved = progress.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
                rows[key] = json.loads(saved[0]) if saved else None
            row = rows[key]
            if (not row or row.get('scope') != ANCHOR_SCOPE or not same_store(store,row['store'])
                    or not row['started_at'] <= stamp <= min(now,row.get('last_observed_at') or 0)
                    or not set(depth['ids']) <= set(row['ids'])):
                continue
            for sku, price, card in legacy_observations(depth,json.loads(offers)):
                candidates[key,sku].append((price,card))

        updated = set()
        for (key, sku), observations in candidates.items():
            # A second competing record cannot silently win the historical lookup.
            if any(observation != observations[0] for observation in observations[1:]):
                continue
            row = rows[key]
            if any(sku in row.get(field,{}) for field in ('sku_prices','sku_card_observations','sku_price_gaps')):
                continue
            price, card = observations[0]
            row.setdefault('sku_prices', {})[sku] = price
            if card:
                row.setdefault('sku_card_observations', {})[sku] = card
            updated.add(key)
        progress.executemany('UPDATE passes SET data=? WHERE key=?',
                             [(json.dumps(rows[key],ensure_ascii=False),key) for key in updated])
        progress.execute('INSERT INTO catalog_migrations VALUES(?)',(MIGRATION,))
    return True
