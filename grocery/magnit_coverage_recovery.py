"""Reconcile legacy Magnit price samples with their saved promotion receipts."""
from contextlib import closing
from datetime import datetime
from math import isfinite
import sqlite3
import zlib

from .jobs import decode_job
from .ranking import normalized_address


MARKER = 'magnit_promotion_scope_recovered'
SCOPE = 'native_catalog_pages'
CHANNEL = 'magnit_in_store'


def receipt_identity(store, price):
    if not isinstance(store,dict) or not isinstance(price,dict):
        return None
    store_id, address = store.get('id'), store.get('address')
    sku, stamp, amount, basis = (price.get(field) for field in ('id','observed_at','price_rub','price_basis'))
    if (not all(isinstance(value,str) and value for value in (store_id,address,sku,stamp))
            or not isinstance(basis,str) or basis not in ('package','kg','liter','piece')
            or type(amount) not in (int,float) or not isfinite(amount) or amount <= 0
            or price.get('sales_channel') != CHANNEL or price.get('price_audience') == 'personal'
            or price.get('price_is_reference_only') is not False):
        return None
    if not (address := normalized_address(address)):
        return None
    return store_id,address,sku,stamp,amount,basis


def branch_samples(entry):
    for field in ('last_price_example','last_direct_price_example'):
        sample = entry.get(field)
        if isinstance(sample,dict):
            yield sample
    for kind in ('last_prices_by_channel','last_prices_by_scope'):
        values = entry.get(kind)
        if isinstance(values,dict):
            yield from (sample for sample in values.values() if isinstance(sample,dict))


def recovery_candidates(data):
    for entry in data['branches'].values():
        if not isinstance(entry,dict) or entry.get('source') != 'magnit':
            continue
        store = entry.get('store')
        for sample in branch_samples(entry):
            if not sample.get('scope') and not sample.get('catalog_scope'):
                if key := receipt_identity(store,sample):
                    try:
                        viewed = datetime.fromisoformat(key[3])
                        if viewed.tzinfo is not None:
                            yield key,viewed.timestamp(),entry,sample
                    except (ValueError, OverflowError, OSError):
                        continue


def promotion_receipts(jobs_path, cutoff, candidates):
    matched = set()
    with closing(sqlite3.connect(jobs_path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.25)) as db:
        rows = db.execute("SELECT data FROM jobs WHERE state='finished' AND updated>=?",(cutoff,))
        for (raw,) in rows:
            try:
                report = decode_job(raw)
            except (TypeError, ValueError, zlib.error):
                continue
            if (not isinstance(report,dict) or report.get('status') != 'complete'
                    or report.get('source') != 'magnit' or report.get('scope') != SCOPE):
                continue
            offers = report.get('offers')
            if not isinstance(offers,list):
                continue
            for offer in offers:
                if (not isinstance(offer,dict) or offer.get('source') != 'magnit'
                        or offer.get('store_context_verified') is not True or offer.get('fulfillment') != 'pickup'
                        or offer.get('cache_hit')):
                    continue
                key = receipt_identity(offer.get('store'),offer)
                if key in candidates:
                    matched.add(key)
    return matched


def recover_legacy_magnit_promotions(data, jobs_path):
    if data.get(MARKER) or not jobs_path.is_file():
        return
    candidates = list(recovery_candidates(data))
    if not candidates:
        data[MARKER] = True
        return
    try:
        keys = {key for key,_,_,_ in candidates}
        matched = promotion_receipts(jobs_path,min(stamp for _,stamp,_,_ in candidates),keys)
    except (OSError, sqlite3.Error):
        return
    for key, _, entry, sample in candidates:
        if key not in matched:
            continue
        sample.update(scope=SCOPE,price_scope='promotions')
        scopes = entry.get('last_prices_by_scope')
        if not isinstance(scopes,dict):
            scopes = entry['last_prices_by_scope'] = {}
        if receipt_identity(entry['store'],scopes.get('branch_catalog')) == key:
            current = scopes['branch_catalog']
            declared = current.get('scope') or current.get('catalog_scope')
            if not declared or declared == SCOPE:
                scopes.pop('branch_catalog')
        if sample['observed_at'] >= (scopes.get('promotions') or {}).get('observed_at',''):
            scopes['promotions'] = sample
    data[MARKER] = True
