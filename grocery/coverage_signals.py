"""Branch catalog degradation based on comparable observations."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import uuid

from .preferences import sales_scope_allowed


PRICE_AGE_LIMIT_SECONDS = 86400
MIN_SAMPLE = 20
DEPTH_RETAINED_FRACTION = .60
UNKNOWN_INCREASE = .20


def tables(db):
    db.execute('CREATE TABLE IF NOT EXISTS coverage_signal_series(key TEXT PRIMARY KEY, data TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS coverage_signal_incidents(
        key TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(key,kind))''')


def stamp(value):
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None
    except (ValueError,TypeError):
        return None


def update_incident(db, key, kind, context, observed_at, reason, details=None):
    raw = db.execute('SELECT data FROM coverage_signal_incidents WHERE key=? AND kind=?', (key,kind)).fetchone()
    incident = json.loads(raw[0]) if raw else None
    if reason:
        if not incident or incident['resolved_at']:
            incident = dict(context, id=uuid.uuid4().hex, kind=kind, opened_at=observed_at, resolved_at=None)
        incident.update(last_observed_at=observed_at, reason=reason, details=details or {})
    elif incident and incident['resolved_at'] is None:
        incident['resolved_at'] = observed_at
    else:
        return
    db.execute('INSERT OR REPLACE INTO coverage_signal_incidents VALUES(?,?,?)', (key,kind,json.dumps(incident)))


def observe(db, *, source, store_id, channel, scope, series, observed_at, count=None, unknown=None,
            sample_count=None, error=None, previous_count=None, category_id=None, failure_details=None):
    """Call within the transaction that stored a terminal result or structural failure."""
    observed = stamp(observed_at)
    if not observed or not sales_scope_allowed(source, channel):
        return
    observed_at = observed.isoformat()
    key = json.dumps([source,store_id,channel,scope,series],separators=(',',':'))
    raw = db.execute('SELECT data FROM coverage_signal_series WHERE key=?', (key,)).fetchone()
    history = json.loads(raw[0]) if raw else {}
    if history and observed_at <= history['last_observed_at']:
        return
    context = {'source':source,'store_id':store_id,'channel':channel,'scope':scope}
    if category_id is not None:
        context['category_id'] = category_id
    if error == 'sku_count_dropped':
        update_incident(db, key, 'depth_drop', context, observed_at, error,
                        {'previous_unique_skus':previous_count,'unique_skus':count})
    elif error:
        update_incident(db, key, 'reading_failed', context, observed_at, error, failure_details)
    elif count is not None:
        update_incident(db, key, 'reading_failed', context, observed_at, None)
        before = history.get('count')
        dropped = before is not None and before >= MIN_SAMPLE and count < before * DEPTH_RETAINED_FRACTION
        update_incident(db, key, 'depth_drop', context, observed_at, 'sku_count_dropped' if dropped else None,
                        {'previous_unique_skus':before,'unique_skus':count})
        if not dropped:
            history['count'] = count
            sample = history.get('price_sample')
            if type(unknown) is int and type(sample_count) is int and 0 <= unknown <= sample_count and sample_count >= MIN_SAMPLE:
                raised = bool(sample and unknown >= sample['unknown'] + 2 and
                              (unknown/sample_count - sample['unknown']/sample['count']) >= UNKNOWN_INCREASE - 1e-9)
                update_incident(db, key, 'unknown_price_growth', context, observed_at,
                    'unverified_price_share_increased' if raised else None,
                    {'previous_unknown_prices':sample['unknown'] if sample else None,
                     'previous_sample_skus':sample['count'] if sample else None,
                     'unknown_prices':unknown,'sample_skus':sample_count})
                if not raised:
                    history['price_sample'] = {'count':sample_count,'unknown':unknown}
    history['last_observed_at'] = observed_at
    db.execute('INSERT OR REPLACE INTO coverage_signal_series VALUES(?,?)', (key,json.dumps(history)))


def stale_prices(journal, clock):
    for row in journal.get('branches', {}).values():
        source = row.get('source')
        store_id = row.get('store_id')
        if not source or not store_id:
            continue
        prices = dict(row.get('last_prices_by_channel') or {})
        legacy = row.get('last_price_example') or {}
        if legacy.get('sales_channel'):
            prices.setdefault(legacy['sales_channel'], legacy)
        for channel, evidence in prices.items():
            previous = stamp(evidence.get('observed_at'))
            if (not previous or not sales_scope_allowed(source, channel)
                    or evidence.get('sales_channel', channel) != channel or evidence.get('price_is_reference_only')):
                continue
            expires = previous + timedelta(seconds=PRICE_AGE_LIMIT_SECONDS)
            if clock <= expires:
                continue
            key = json.dumps([source,store_id,channel,previous.isoformat()],separators=(',',':'))
            yield {'id':hashlib.sha256(key.encode()).hexdigest()[:32], 'source':source,
                   'store_id':store_id,'channel':channel,'scope':'priced_branch_observation',
                   'kind':'price_stale','reason':'last_verified_price_older_than_limit',
                   'opened_at':expires.isoformat(),'last_observed_at':previous.isoformat(),'resolved_at':None,
                   'details':{'last_verified_price_at':previous.isoformat(),'max_age_seconds':PRICE_AGE_LIMIT_SECONDS}}


def report(path, journal, *, clock=None, include_resolved=False):
    clock = clock or datetime.now(timezone.utc)
    incidents = list(stale_prices(journal, clock))
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='coverage_signal_incidents'").fetchone():
                rows = (json.loads(row[0]) for row in db.execute('SELECT data FROM coverage_signal_incidents'))
                incidents.extend(row for row in rows
                                 if sales_scope_allowed(row.get('source'), row.get('channel'))
                                 and (include_resolved or row['resolved_at'] is None))
    incidents.sort(key=lambda row:(row['opened_at'],row['source'],row['store_id'],row['id']),reverse=True)
    return {'as_of':clock.isoformat(),'price_max_age_seconds':PRICE_AGE_LIMIT_SECONDS,'signals':incidents}
