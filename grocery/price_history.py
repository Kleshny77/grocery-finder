"""Bounded local observations, never a manufactured reference price."""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from statistics import median
from contextlib import contextmanager
from itertools import chain

from .discounts import apply_quantity_promotion
from .models import Offer
from .normalize import finalize_offer
from .preferences import EXCLUDED_SOURCES, EXCLUDED_SALES_CHANNELS


def key(o):
    context = o.store.id if o.fulfillment == 'pickup' and o.store else o.catalog_verified_address
    # Older Fix Price series could mix package variants under one product id.
    product = f'offer:{o.id}' if o.source=='fixprice' else o.catalog_product_id or o.id
    parts = (o.source, o.sales_channel, product, o.name, o.amount,
             o.amount_unit, o.price_basis, o.fulfillment, context, o.requires_loyalty, o.applied_min_quantity)
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


class PriceHistory:
    def __init__(self, runtime):
        path = runtime / 'price-history.sqlite3'
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        self.path = path
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS prices (identity TEXT, observed TEXT, price REAL, '
                       'PRIMARY KEY(identity, observed, price))')
            db.execute('CREATE INDEX IF NOT EXISTS price_time ON prices(observed)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, request, result):
        if result.cache_hit or result.source in EXCLUDED_SOURCES or result.status not in {'ok', 'partial'}:
            return
        rows = []
        for raw in chain(result.offers, result.catalog_price_evidence):
            if (raw.cache_hit or raw.price_is_reference_only or raw.source != result.source
                or raw.sales_channel in EXCLUDED_SALES_CHANNELS):
                continue
            if not ((raw.fulfillment == 'pickup' and raw.store_context_verified and raw.store)
                or (raw.catalog_context_verified and raw.catalog_verified_address)):
                continue
            offer = finalize_offer(apply_quantity_promotion(raw.model_copy(deep=True), request))
            try:
                parsed = datetime.fromisoformat(offer.observed_at.replace('Z', '+00:00'))
                if parsed.tzinfo is None: continue
                stamp = parsed.astimezone(timezone.utc).isoformat()
            except ValueError:
                continue
            rows.append((key(offer), stamp, offer.price_rub))
        with self.connect() as db:
            db.executemany('INSERT OR IGNORE INTO prices VALUES (?,?,?)', rows)
            cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
            db.execute('DELETE FROM prices WHERE observed < ?', (cutoff,))
            db.execute('DELETE FROM prices WHERE rowid IN (SELECT rowid FROM prices ORDER BY observed DESC LIMIT -1 OFFSET 100000)')

    def branch_contexts(self):
        from .coverage_journal import load_journal
        return load_journal(self.path.with_name('coverage-observations.json'))['branches']

    def summarize(self, offer, *, branch_contexts=None):
        lower_bound = ''
        if offer.fulfillment=='pickup' and offer.store:
            from .ranking import normalized_address
            contexts = self.branch_contexts() if branch_contexts is None else branch_contexts
            entry = contexts.get(f'{offer.source}:{offer.store.id}',{})
            if moved := entry.get('location_changed_at'):
                address = (entry.get('store') or {}).get('address')
                if normalized_address(address) != normalized_address(offer.store.address):
                    return {'status':'store_context_changed','observed_days':0,'observations':[],
                            'median_daily_price_rub':None,'saving_vs_history_percent':None}
                lower_bound = datetime.fromisoformat(moved).astimezone(timezone.utc).isoformat()
        with self.connect() as db:
            rows = db.execute('SELECT observed,price FROM prices WHERE identity=? AND observed>=? AND observed<? '
                'ORDER BY observed DESC LIMIT 100', (key(offer),lower_bound,offer.observed_at.replace('Z', '+00:00'))).fetchall()
        # Three observed days, not three repeated polls of the same promotion.
        daily = {}
        for stamp, price in rows:
            daily.setdefault(stamp[:10], []).append(price)
        baseline = median([median(v) for v in daily.values()]) if len(daily) >= 3 else None
        return {'status': 'observed_history' if baseline else 'insufficient_history',
                'observed_days': len(daily), 'observations': [{'observed_at': t, 'price_rub': p} for t,p in rows[:20]],
                'median_daily_price_rub': baseline,
                'saving_vs_history_percent': round(100 * (1 - offer.price_rub / baseline), 1) if baseline else None,
                'note': 'Только собственные наблюдения за 90 дней; условия и филиал совпадают.'}

    def decorate(self, ranked):
        memo = {}
        branch_contexts = self.branch_contexts()
        def visit(value):
            if isinstance(value, Offer):
                identity = (key(value), value.observed_at, value.price_rub)
                if identity not in memo:
                    memo[identity] = self.summarize(value,branch_contexts=branch_contexts)
                value.metrics['price_history'] = memo[identity]
            elif isinstance(value, dict):
                if all(k in value for k in ('id', 'price_rub', 'source', 'metrics')):
                    offer = Offer.model_validate(value)
                    visit(offer)
                    value['metrics']['price_history'] = offer.metrics['price_history']
                else:
                    for child in value.values(): visit(child)
            elif isinstance(value, list):
                for child in value: visit(child)
        visit(ranked)
