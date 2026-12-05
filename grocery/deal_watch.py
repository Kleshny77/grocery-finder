"""Daily, bounded API checks with a durable baseline for genuinely new findings."""
import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .market import identity
from .models import Offer, now
from .selected_refresh import context_equal, same_variant
from .product_identity import product_keys
from .preferences import include_in_new_deals, sales_scope_allowed, source_policy
from .discounts import checkout_prices
from .offer_state import catalog_availability_observation, catalog_order_unavailable, fresh_observation, observation

ROOT = Path(__file__).resolve().parents[1]
CORE = ['pyaterochka', 'magnit', 'dixy', 'perekrestok', 'krasnoe_beloe', 'lenta']
EXTRA = ['yarche', 'chizhik', 'fasol', 'fixprice', 'coolclever', 'magnolia',
         'avoska', 'avokado', 'dobryninsky', 'amwine', 'winelab', 'bristol', 'u_palycha', 'azbuka', 'auchan', 'vkusvill']
QUERIES = [['шоколад', 'кофе', 'сыр', 'стиральный порошок'],
           ['творог', 'йогурт', 'напиток', 'шампунь'],
           ['курица', 'рыба', 'макароны', 'сковорода'],
           ['молоко', 'чай', 'печенье', 'моющее средство'],
           ['рис', 'консервы', 'ягоды', 'посуда']]
PROMOTION_ROTATION = ['magnit', 'perekrestok', 'chizhik', 'yarche', 'pyaterochka', 'avoska', 'avokado', 'dobryninsky', 'bristol']
EXTRA=[s for s in EXTRA if source_policy(s)['scheduled_discovery']]
PROMOTION_ROTATION=[s for s in PROMOTION_ROTATION if source_policy(s)['scheduled_discovery']]


def daily_check(last_run, clock=None):
    local=(clock or datetime.now(timezone.utc)).astimezone(ZoneInfo('Europe/Moscow'))
    due=local.replace(hour=10,minute=0,second=0,microsecond=0)
    if local < due:
        state='waiting'
    elif last_run and datetime.fromisoformat(last_run['started_at']) >= due:
        state=last_run['status']
    else:
        state='missed'
    return {'date':local.date().isoformat(),'scheduled_at':due.isoformat(),'state':state}


def run_status(row):
    if row is None:
        return None
    run_id, started_at, finished_at, status, summary = row
    try:
        detail = json.loads(summary) if summary else {}
    except ValueError:
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    return {
        'run_id': run_id, 'started_at': started_at, 'finished_at': finished_at,
        'status': status, 'summary': summary, 'scope': detail.get('scope', 'daily'),
        'phase': detail.get('phase'), 'error_code': detail.get('error_code'),
        'wishlist_check_status': detail.get('wishlist_check_status'),
        'report_error': detail.get('report_error'), 'sleep_guard': detail.get('sleep_guard'),
        'wishlist_recovery': detail.get('wishlist_recovery'),
        'wishlist_run_summary': detail.get('wishlist_summary'),
        'new_deals_this_check': detail.get('new_deals_this_check'),
    }


def recent(o, as_of=None):
    return fresh_observation(o.get('observed_at'), max_age=600, as_of=as_of, cached=o.get('cache_hit'))


def local_price(o, *, as_of=None):
    store = o.get('store') or {}
    return (o.get('fulfillment') == 'pickup' and o.get('store_context_verified') and store.get('id') and store.get('address')
            and store.get('distance_m') is not None and store['distance_m'] <= 3000
            and o.get('price_rub', 0) > 0 and not o.get('price_is_reference_only')
            and o.get('price_audience') != 'personal'
            and sales_scope_allowed(o.get('source'), o.get('sales_channel'))
            and o.get('availability') != 'unavailable' and o.get('stock') != 0
            and not catalog_order_unavailable(catalog_availability_observation(o, as_of=as_of))
            and not ((o.get('metrics') or {}).get('field_feedback') or {}).get('blocks_recommendation')
            and not o.get('applied_min_quantity'))


def discovery_price(o):
    stock = o.get('stock')
    promotion = o.get('quantity_promotion')
    if stock is not None and promotion and stock < promotion['minimum_quantity']:
        return {**o, 'quantity_promotion': None}
    return o


def high_discount(o, *, at=None):
    if not local_price(o, as_of=at):
        return False
    prices=checkout_prices(discovery_price(o),1,at=at)
    return bool(prices['reference_rub'] and prices['best_unit_rub'] is not None
                and prices['best_unit_rub'] <= prices['reference_rub'] * .5)


def wish_state(row, as_of=None):
    """No inference of disappearance from errors, missing results or stale prices."""
    current = row.get('current')
    if not current or row['check_status'] not in {'refreshed', 'unavailable'}:
        return None
    original = row.get('selected_offer') or row['original']
    if any(not sales_scope_allowed(o.get('source'), o.get('sales_channel')) for o in (current, original)):
        return None
    evidence=observation(current, row['check_status'], as_of=as_of)
    if evidence['state'] == 'unavailable' or catalog_order_unavailable(evidence.get('catalog_availability')):
        return 'unavailable'
    if not evidence['price_fresh']:
        return None
    was_sale = observed_discount(original) is not None
    sale_now = discount(current, at=as_of) is not None
    if was_sale and not sale_now:
        return 'discount_not_listed'
    return 'available'


def discount(o, *, at=None):
    if o.get('price_is_reference_only') or not o.get('price_rub'):
        return None
    return checkout_prices(o, 1, at=at)['best_discount_percent']


def observed_discount(o):
    try:
        at = datetime.fromisoformat(o.get('observed_at'))
    except (TypeError, ValueError):
        at = None
    return discount(o, at=at)


def price_changes(before, after, *, at=None):
    if before.get('price_is_reference_only') or after.get('price_is_reference_only'):
        return []
    changes = []
    if before['price_rub'] != after['price_rub']:
        changes.append('price')
    if observed_discount(before) != discount(after, at=at):
        changes.append('discount')
    if any(before.get(field) != after.get(field)
           for field in ('requires_loyalty','quantity_promotion','weight_promotion')):
        changes.append('conditions')
    return changes


class Ledger:
    def __init__(self, runtime):
        self.path = Path(runtime) / 'deal-watch.sqlite3'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS seen(key TEXT PRIMARY KEY, observed_at TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS wishes(key TEXT PRIMARY KEY, status TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY, category TEXT NOT NULL,data TEXT NOT NULL,created_at TEXT NOT NULL,acknowledged_at TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS delivery_evidence(event_id TEXT PRIMARY KEY,presented_at TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS delivery_failures(event_id TEXT PRIMARY KEY,reported_at TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS chat_attempts(
                event_id TEXT, attempt_id TEXT, prepared_at TEXT NOT NULL, PRIMARY KEY(event_id,attempt_id))''')
            db.execute('CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,started_at TEXT,finished_at TEXT,status TEXT,summary TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS run_steps(
                run_id TEXT, name TEXT, payload TEXT NOT NULL, PRIMARY KEY(run_id,name))''')
            if 'snapshot' not in {r[1] for r in db.execute('PRAGMA table_info(wishes)')}:
                db.execute('ALTER TABLE wishes ADD COLUMN snapshot TEXT')
        self.path.chmod(0o600)

    def seed(self, offers, wished):
        """Existing known discounts are a baseline, not a new notification."""
        with closing(sqlite3.connect(self.path)) as db, db:
            for o in offers:
                if high_discount(o):
                    for k in product_keys(o):
                        db.execute('INSERT OR IGNORE INTO seen VALUES(?,?)', (k, o['observed_at']))
            for row in wished:
                state = wish_state(row) or 'available'
                db.execute('INSERT OR IGNORE INTO wishes(key,status,snapshot) VALUES(?,?,?)',
                           (row['key'], state, json.dumps(row.get('current') or row['original'], ensure_ascii=False)))

    def compare(self, offers, wishlist, *, check_wishes=True, as_of=None):
        reviewed = (set(wishlist['reviewed_keys']) if 'reviewed_keys' in wishlist else
                    {key for row in wishlist['items'] if row['disposition'] != 'pending'
                     for key in product_keys(row['original'])})
        wishes, discovered = [], []
        from collections import Counter, defaultdict
        sources = defaultdict(Counter)
        eligible = []
        for offer in offers:
            counts = sources[offer['source']]
            counts['rows'] += 1
            if not local_price(offer, as_of=as_of) or not recent(offer, as_of):
                continue
            counts['fresh_local_rows'] += 1
            offer = discovery_price(offer)
            if checkout_prices(offer, 1, at=as_of)['best_unit_rub'] is None:
                continue
            if high_discount(offer, at=as_of):
                counts['threshold_rows'] += 1
            eligible.append(offer)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            summary = {'total': 0, 'discounted': 0, 'without_discount': 0, 'unavailable': 0, 'unverified': []}
            for row in wishlist['items'] if check_wishes else []:
                if row['disposition'] != 'wishlist':
                    continue
                summary['total'] += 1
                original = row['original']
                def unknown(reason):
                    summary['unverified'].append({'name': original['name'], 'source': original['source'],
                        'store': (original.get('store') or {}).get('address'), 'reason': reason})
                current_state = wish_state(row, as_of)
                if current_state is None:
                    unknown(row['check_status'] if row['check_status'] not in {'refreshed','unavailable'} else 'stale')
                    continue
                record = db.execute('SELECT status,snapshot FROM wishes WHERE key=?', (row['key'],)).fetchone()
                previous = record[0] if record else 'available'
                before = json.loads(record[1]) if record and record[1] else row['original']
                after = row['current']
                # A cheaper/different branch is not a price change at the saved branch.
                a, b = Offer.model_validate(before), Offer.model_validate(after)
                if a.id != b.id or not context_equal(a, b) or not same_variant(a, b):
                    unknown('identity_or_context_changed')
                    continue
                if record and before.get('observed_at') and datetime.fromisoformat(before['observed_at']) > datetime.fromisoformat(after['observed_at']):
                    unknown('superseded')
                    continue
                current_discount = discount(after, at=as_of)
                bucket = 'unavailable' if current_state == 'unavailable' else 'discounted' if current_discount else 'without_discount'
                summary[bucket] += 1
                changes = price_changes(before, after, at=as_of)
                kind = None
                if current_state != previous and current_state != 'available':
                    kind = current_state
                elif current_state == 'available' and previous == 'unavailable':
                    kind = 'available_again'
                elif current_state == 'available' and previous == 'discount_not_listed':
                    kind = 'discount_restored'
                elif current_state != 'unavailable' and changes:
                    kind = 'price_changed' if 'price' in changes else 'discount_changed' if 'discount' in changes else 'conditions_changed'
                if kind:
                    wishes.append({'kind': kind, 'changes': changes, 'previous': before,
                        'original': row['original'], 'current': after,
                        'price_change_rub': round(after['price_rub'] - before['price_rub'], 2)
                            if not (before.get('price_is_reference_only') or after.get('price_is_reference_only')) else None,
                        'previous_discount_percent': observed_discount(before), 'discount_percent': current_discount,
                        'product_url': row.get('product_url'), 'checked_at': row['checked_at']})
                db.execute('INSERT INTO wishes(key,status,snapshot) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET status=excluded.status,snapshot=excluded.snapshot',
                           (row['key'], current_state, json.dumps(after, ensure_ascii=False)))
            if check_wishes:
                scope=wishlist.get('check_summary')
                if scope:
                    summary['check_scope']={k:v for k,v in scope.items() if k!='outcomes'}
                summary['checked_at'] = (as_of or datetime.now(timezone.utc)).isoformat()
                summary['changes_this_check'] = len(wishes)
                db.execute("INSERT OR REPLACE INTO settings VALUES('wishlist_summary',?)", (json.dumps(summary, ensure_ascii=False),))
            # Cheapest observed price takes precedence over a larger crossed-out price.
            considered = set()
            for o in sorted(eligible, key=lambda o: ((checkout_prices(o, 1, at=as_of)['best_unit_rub'] or float('inf')), o['store']['distance_m'])):
                if not include_in_new_deals(o):
                    continue
                keys = product_keys(o)
                if considered.intersection(keys):
                    continue
                considered.update(keys)
                if not high_discount(o, at=as_of):
                    continue
                exists = any(db.execute('SELECT 1 FROM seen WHERE key=?', (k,)).fetchone() for k in keys)
                counts = sources[o['source']]
                counts['threshold_distinct'] += 1
                if not exists and not reviewed.intersection(keys):
                    counts['new'] += 1
                    discovered.append({**o, 'discount_percent': discount(o, at=as_of)})
                for k in keys:
                    db.execute('INSERT OR IGNORE INTO seen VALUES(?,?)', (k, o['observed_at']))
            for category,events in [('wishlist_events',wishes),('new_deals',discovered)]:
                for event in events:
                    event['event_id']=uuid.uuid4().hex
                    db.execute('INSERT INTO outbox VALUES(?,?,?,?,NULL)',(event['event_id'],category,json.dumps(event,ensure_ascii=False),now()))
        discovered.sort(key=lambda o: (-o['discount_percent'], (checkout_prices(o, 1, at=as_of)['best_unit_rub'] or float('inf'))))
        return {'discovery_by_source': dict(sources), 'wishlist_events': wishes, 'new_deals': discovered,
                'event_count': len(wishes) + len(discovered), 'wishlist_summary': summary if check_wishes else None}

    def _archived_events(self):
        wishlist=self.path.with_name('wishlist.sqlite3')
        if not wishlist.is_file():
            return
        with closing(sqlite3.connect(wishlist)) as state:
            if not state.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='removed_deals'").fetchone():
                return
            for event_id, raw in state.execute('SELECT id,event FROM removed_deals'):
                event=json.loads(raw)
                event.update(previous_discount_percent=observed_discount(event['previous']),
                             discount_percent=observed_discount(event['current']))
                yield event_id,event

    def sync_wishlist_events(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executemany('INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,NULL)',
                ((event_id,'wishlist_events',json.dumps(event,ensure_ascii=False),event['checked_at'])
                 for event_id,event in self._archived_events()))

    def pending(self):
        result={'wishlist_events':[],'new_deals':[],'delivery_checks':[]}
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN')
            known = {row[0] for row in db.execute("SELECT id FROM outbox WHERE category='wishlist_events'")}
            for category,raw in db.execute('SELECT category,data FROM outbox WHERE acknowledged_at IS NULL ORDER BY created_at,id'):
                event=json.loads(raw)
                shown=db.execute('SELECT presented_at FROM delivery_evidence WHERE event_id=?',(event['event_id'],)).fetchone()
                failed=db.execute('SELECT reported_at FROM delivery_failures WHERE event_id=?',(event['event_id'],)).fetchone()
                event['delivery_state']='user_reported_not_seen' if failed else 'presented_unread' if shown else 'queued';event['presented_at']=shown[0] if shown else None
                event['not_seen_reported_at']=failed[0] if failed else None
                attempted=db.execute('SELECT MAX(prepared_at) FROM chat_attempts WHERE event_id=?',
                                     (event['event_id'],)).fetchone()[0]
                event['chat_prepared_at']=attempted
                result.setdefault(category,[]).append(event)
            for event_id,event in self._archived_events():
                if event_id not in known:
                    result['wishlist_events'].append({**event,'delivery_state':'queued','presented_at':None,
                                                       'not_seen_reported_at':None,'chat_prepared_at':None})
            saved=db.execute("SELECT value FROM settings WHERE key='wishlist_summary'").fetchone()
            result['wishlist_summary']=json.loads(saved[0]) if saved else None
            last_daily=self.last_daily_run(db)
            manual=db.execute("""SELECT id,started_at,finished_at,status,summary FROM runs
                WHERE CASE WHEN json_valid(summary) THEN json_extract(summary,'$.scope') END='wishlist_only'
                ORDER BY started_at DESC LIMIT 1""").fetchone()
            success=db.execute("""SELECT started_at,finished_at,status FROM runs
                WHERE status IN ('complete','partial')
                AND COALESCE(CASE WHEN json_valid(summary) THEN json_extract(summary,'$.wishlist_check_status') END,'complete')='complete'
                AND COALESCE(CASE WHEN json_valid(summary) THEN json_extract(summary,'$.scope') END,'daily')='daily'
                ORDER BY finished_at DESC LIMIT 1""").fetchone()
        result['event_count']=len(result['wishlist_events'])+len(result['new_deals'])+len(result['delivery_checks'])
        result['last_run']=last_daily
        result['last_manual_wishlist_run']=run_status(manual)
        result['last_successful_run']=dict(zip(('started_at','finished_at','status'),success)) if success else None
        result['daily_check']=daily_check(result['last_run'])
        result['scheduled_check_overdue']=result['daily_check']['state']=='missed'
        result['note']='Неподтверждённые сообщения сохраняются до отметки «Прочитано». Время события — время наблюдения, не текущая цена.'
        return result

    def delivery_test(self, attempt='20261117', code='4817'):
        event={'event_id':'delivery-test-'+attempt,'kind':'delivery_test',
               'name':'Проверка уведомлений · код '+code,'observed_at':now(),
               'message':'Тест доставки уведомления. Если увидел его в чате, ответь кодом '+code+'.'}
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,NULL)',(event['event_id'],'delivery_checks',json.dumps(event,ensure_ascii=False),now()))
            saved, = db.execute('SELECT data FROM outbox WHERE id=?',(event['event_id'],)).fetchone()
        return json.loads(saved)

    def presented(self,ids):
        self.sync_wishlist_events()
        with closing(sqlite3.connect(self.path)) as db,db:
            for key in ids:
                if db.execute('SELECT 1 FROM outbox WHERE id=? AND acknowledged_at IS NULL',(key,)).fetchone():db.execute('INSERT OR IGNORE INTO delivery_evidence VALUES(?,?)',(key,now()))
        return {'status':'presented_not_read'}

    def not_seen(self,ids):
        self.sync_wishlist_events()
        with closing(sqlite3.connect(self.path)) as db,db:
            for key in ids:
                if db.execute('SELECT 1 FROM outbox WHERE id=? AND acknowledged_at IS NULL',(key,)).fetchone():db.execute('INSERT OR REPLACE INTO delivery_failures VALUES(?,?)',(key,now()))
        return {'status':'user_reported_not_seen'}

    def acknowledge(self,ids):
        self.sync_wishlist_events()
        with closing(sqlite3.connect(self.path)) as db,db:
            for key in ids:db.execute('UPDATE outbox SET acknowledged_at=? WHERE id=? AND acknowledged_at IS NULL',(now(),key))
        return {'status':'acknowledged','event_ids':ids}

    def prepare_chat(self, attempt_id, ids):
        self.sync_wishlist_events()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.executemany('''INSERT OR IGNORE INTO chat_attempts
                SELECT id,?,? FROM outbox WHERE id=? AND acknowledged_at IS NULL''',
                ((attempt_id,now(),key) for key in ids))
        return {'status':'prepared_not_delivered','attempt_id':attempt_id}

    def start_run(self, scope='daily', *, scheduled=False):
        key=uuid.uuid4().hex
        stamp=now()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if scheduled:
                previous = self.last_daily_run(db)
                today = daily_check(previous, datetime.fromisoformat(stamp))
                if previous and today['state'] in {'running','error','interrupted'}:
                    db.execute("UPDATE runs SET status='running',finished_at=NULL,summary=? WHERE id=?",
                               (json.dumps({'phase':'resuming','scope':scope}),previous['run_id']))
                    return previous['run_id']
            db.execute("UPDATE runs SET status='interrupted',finished_at=? WHERE status='running'",(stamp,))
            db.execute('INSERT INTO runs VALUES(?,?,NULL,?,?)',(key,stamp,'running',json.dumps({'phase':'startup','scope':scope})))
            db.execute('DELETE FROM run_steps WHERE run_id IN (SELECT id FROM runs WHERE finished_at<?)',
                       (datetime.fromtimestamp(time.time()-7*86400, timezone.utc).isoformat(),))
        return key

    def step(self, run_id, name, work):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT payload FROM run_steps WHERE run_id=? AND name=?',(run_id,name)).fetchone()
        if row:
            return json.loads(row[0])
        payload = work()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('INSERT INTO run_steps VALUES(?,?,?)',(run_id,name,json.dumps(payload,ensure_ascii=False)))
        return payload

    def last_daily_run(self, db=None):
        if db is None:
            with closing(sqlite3.connect(self.path)) as connection:
                return self.last_daily_run(connection)
        row=db.execute("""SELECT id,started_at,finished_at,status,summary FROM runs
            WHERE COALESCE(CASE WHEN json_valid(summary) THEN json_extract(summary,'$.scope') END,'daily')='daily'
            ORDER BY started_at DESC LIMIT 1""").fetchone()
        return run_status(row)

    def mark_phase(self, key, phase):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE runs SET summary=json_set(summary,'$.phase',?) WHERE id=? AND status='running'",
                       (phase, key))

    def finish_run(self,key,status,summary,*,advance_cursor=False):
        with closing(sqlite3.connect(self.path)) as db,db:
            changed=db.execute("UPDATE runs SET finished_at=?,status=?,summary=? WHERE id=? AND status='running'",
                               (now(),status,json.dumps(summary,ensure_ascii=False),key))
            if advance_cursor and changed.rowcount:
                db.execute("""INSERT INTO settings VALUES('cursor','1')
                    ON CONFLICT(key) DO UPDATE SET value=CAST(settings.value AS INTEGER)+1""")

    def cursor(self, advance=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("SELECT value FROM settings WHERE key='cursor'").fetchone()
            n = int(row[0]) if row else 0
            if advance:
                db.execute("INSERT INTO settings VALUES('cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(n + 1),))
            return n

    def scan_position(self, source, update=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            key = 'promotion:' + source
            if update is not None:
                db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, json.dumps(update)))
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else {'store_offset': 0, 'pages': []}


def plan(cursor):
    extra = [EXTRA[((cursor // 2) * 6 + i) % len(EXTRA)] for i in range(6)]
    queries = QUERIES[cursor % len(QUERIES)]
    offset = (cursor // len(QUERIES)) % len(queries)
    queries = queries[offset:] + queries[:offset]
    return [dict(query='Новые скидки от 50%', queries=queries, sources=sources,
                 location={'radius_m': 3000}, mode='price', purpose='general', refresh=True,
                 verified_only=True, catalog_only=True, allow_loyalty=True, limit=100,
                 per_source_limit=24, budget_seconds=seconds, max_requests=150)
            for sources, seconds in ((CORE[cursor % len(CORE):] + CORE[:cursor % len(CORE)], 100), (extra, 50))]


def promotion_request(ledger, source):
    position = ledger.scan_position(source)
    request = {'source': source, 'location': {'radius_m': 3000}, 'budget_seconds': 75,
               'max_requests': 150, 'max_pages': 20, 'allow_loyalty': True}
    # Alternate branch discovery with unfinished pages; a large store cannot monopolize the rotation.
    clock = time.time()
    ready = [p for p in position['pages'] if p.get('retry_after', 0) <= clock]
    prefer_continuation = position.get('last_was_breadth', True) or (
        source != 'magnit' and not position['store_offset'])
    if ready and prefer_continuation:
        page = ready[0]
        request.update(store_ids=[page['id']], page_offset=page['offset'])
    else:
        request['store_offset'] = position['store_offset']
        if source == 'magnit':
            request['max_pages'] = 4
            paused = [p['id'] for p in position['pages'] if p.get('retry_after', 0) > clock]
            if paused:
                request['skip_store_ids'] = paused[:100]
    return request


def promotion_plan(ledger, cursor):
    chosen = PROMOTION_ROTATION[cursor % len(PROMOTION_ROTATION)]
    return [promotion_request(ledger, source) for source in ('dixy', chosen)]


def advance_promotion(ledger, request, result):
    position = ledger.scan_position(request['source'])
    pages = {p['id']: p for p in position['pages']}
    if not request.get('store_ids'):
        position['store_offset'] = result.get('next_store_offset') or 0
    for branch in result.get('branches', []):
        store_id = branch['store_id']
        scan = branch.get('scan') or {}
        if not scan and branch.get('state') in {'not_checked', 'unmapped'}:
            continue
        if not scan and branch.get('state') != 'unavailable':
            continue
        old = pages.pop(store_id, {})
        offset = scan.get('next_offset')
        if request['source']=='magnit' and scan.get('stop_reason') in {'repeated_page','catalog_total_changed'}:
            offset = 0
        if branch.get('state') == 'unavailable' or scan.get('stop_reason'):
            pages[store_id] = {'id':store_id, 'offset':offset if offset is not None else old.get('offset', 0),
                               'retry_after':time.time()+900}
        elif offset is not None:
            pages[store_id] = {'id': store_id, 'offset': offset}
    position['pages'] = list(pages.values())
    position['last_was_breadth'] = not bool(request.get('store_ids'))
    ledger.scan_position(request['source'], position)


def wait_job(client, result, prefix, timeout):
    deadline = time.monotonic() + timeout
    job_id = result.get('job_id')
    failures = 0
    while result.get('status') == 'running':
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Ожидание фоновой проверки превысило лимит')
        if not isinstance(job_id, str) or result.get('job_id') != job_id:
            raise ValueError('Сервер не подтвердил идентификатор фоновой проверки')
        try:
            result = client.get(prefix + job_id, timeout=min(35, remaining)).raise_for_status().json()
        except (httpx.TransportError, httpx.HTTPStatusError) as error:
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code not in {429, 500, 502, 503, 504}:
                raise
            # Poll only the job that already exists. Never repeat its start request.
            failures += 1
            delay = .4 * failures
            if failures > 2 or time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
        else:
            failures = 0
    return result.get('result', result)


def watched_job(client, path, prefix, timeout, *, attempt_key, request=None):
    def start(key):
        options = {'headers':{'Idempotency-Key':key}} if key else {}
        if request is not None:
            options['json'] = request
        try:
            return client.post(path, **options).raise_for_status().json()
        except httpx.TransportError:
            if not key:
                raise
            return client.post(path, **options).raise_for_status().json()

    first = start(attempt_key)
    result = wait_job(client, first, prefix, timeout)
    if attempt_key and result.get('stop_reason') == 'process_interrupted':
        first = start(attempt_key+':resume')
        result = wait_job(client, first, prefix, timeout)
    return first.get('job_id'), result


def collect_queries(client, request, ledger, wishes, events, batches, *, native_only=False, attempt_key=None):
    try:
        _, result = watched_job(client, '/api/deals-jobs/start?wait_seconds=0', '/api/search-jobs/', 190,
                                request=request, attempt_key=attempt_key)
        sid = result.get('search_id')
        audit = {}
        if sid:
            rows = client.get('/api/search/' + sid + '/catalog-prices').raise_for_status().json().get('offers', [])
            if native_only:
                rows = [o for o in rows if o['sales_channel'] == 'dixy_web_store']
            fresh_events = ledger.compare(rows, wishes, check_wishes=False)
            events['new_deals'].extend(fresh_events['new_deals'])
            audit = fresh_events['discovery_by_source']
        batches.append({'sources': request['sources'], 'queries': request['queries'],
                        'attempts': result.get('category_attempts', []), 'discovery_by_source': audit,
                        'tasks_not_completed': result.get('tasks_not_completed'),
                        'status': result.get('status', 'complete')})
    except Exception as e:
        batches.append({'sources': request['sources'], 'queries': request['queries'], 'status': 'error', 'error': type(e).__name__})


def dixy_followup(report, seconds, requests, cursor):
    # A publisher's advertised price with unclear terms is only a search hint.
    # Only native prices read independently in their own branch can enter the list.
    if seconds < 20 or requests < 12:
        return None
    candidates = set()
    for o in report.get('offers', []):
        promo = o.get('metrics', {}).get('publisher_promotion') or {}
        advertised = promo.get('advertised_price_rub')
        if advertised and 2 * advertised <= (promo.get('advertised_regular_rub') or 0) and recent(o):
            words = o['name'].split(',')[0].split()
            query = ' '.join(words[:2])[:150]
            if len(query) >= 2:
                candidates.add(query)
    if candidates:
        terms = sorted(candidates)
        return dict(queries=[terms[cursor % len(terms)]], sources=['dixy'], location={'radius_m':3000},
                    budget_seconds=min(40, int(seconds)), max_requests=min(48, requests),
                    refresh=True, verified_only=True, catalog_only=True, allow_loyalty=True)


@contextmanager
def keep_awake():
    command = Path('/usr/bin/caffeinate')
    if not command.is_file():
        yield 'unavailable'
        return
    try:
        # An idle-sleep assertion belongs only to this run, never to a daemon.
        helper = subprocess.Popen([str(command), '-i', '-w', str(os.getpid())],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
    except OSError:
        yield 'unavailable'
        return
    try:
        yield 'requested'
    finally:
        try:
            if helper.poll() is None:
                helper.terminate()
            helper.wait(timeout=2)
        except subprocess.TimeoutExpired:
            helper.kill()
            helper.wait()
        except ProcessLookupError:
            pass


@contextmanager
def watch_lock(runtime):
    with (runtime / 'deal-watch.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def scheduled_run_due(last_run, clock, *, grace_minutes=0):
    check=daily_check(last_run, clock)
    if clock.timestamp() < datetime.fromisoformat(check['scheduled_at']).timestamp() + grace_minutes*60:
        return False
    if check['state']=='missed':
        return True
    if check['state'] in {'running','error','interrupted'}:
        # With the process lock held, a lingering running row cannot have a live owner.
        attempted=datetime.fromisoformat(last_run['finished_at'] or last_run['started_at'])
        return (clock-attempted).total_seconds() >= 30*60
    return False


def run(runtime, *, sleep_guard='not_requested', wishlist_only=False, scheduled=False):
    ledger = Ledger(runtime)
    scope='wishlist_only' if wishlist_only else 'daily'
    run_id = ledger.start_run(scope, scheduled=scheduled)
    try:
        _run(runtime, ledger, run_id, sleep_guard, scope=scope, scheduled=scheduled)
    except Exception as error:
        with closing(sqlite3.connect(ledger.path)) as db:
            saved, = db.execute('SELECT summary FROM runs WHERE id=?', (run_id,)).fetchone()
        phase = json.loads(saved).get('phase') if saved else None
        ledger.finish_run(run_id, 'error', {'phase':phase, 'error_type':type(error).__name__,
                          'error_code':getattr(error, 'code', 'run_failed'), 'pending_preserved':True,
                          'sleep_guard':sleep_guard, 'scope':scope})
        raise


def _run(runtime, ledger, run_id, sleep_guard, *, scope, scheduled):
    from .proxy import ensure_server
    ensure_server()
    ledger.mark_phase(run_id, 'wishlist')
    with httpx.Client(base_url='http://127.0.0.1:8847', timeout=35, trust_env=False) as client:
        live_wishes = None
        def verify_wishlist():
            nonlocal live_wishes
            wish_error = None
            try:
                path = '/api/wishlist/refresh'
                formats = (['?compact=true&reuse_recent_checks=true'] if scheduled and scope=='daily' else [])
                formats += ['?compact=true', '']
                for version in formats:
                    try:
                        _, wishes = watched_job(client, path+version, '/api/wishlist/jobs/', 330,
                                                attempt_key=f'{run_id}:wishlist')
                        break
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code != 409 or not version:
                            raise
                        # The same daily attempt may have started before this request format.
                if wishes.get('status') != 'complete' or 'items' not in wishes:
                    raise RuntimeError('Проверка желаемого не завершилась')
                wish_status = 'partial' if wishes.get('check_summary',{}).get('unverified',0) else 'complete'
            except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError) as error:
                wish_error = type(error).__name__
                wishes = client.get('/api/wishlist?monitor=true').raise_for_status().json()
                wishes['items'] = [dict(row, check_status='refresh_failed') for row in wishes['items']]
                wish_status = 'unverified'
            live_wishes = wishes
            return {'wishlist_check_status':wish_status,'wishlist_error':wish_error,
                    'wishlist_recovery':wishes.get('recovery'),
                    'wishlist_summary':ledger.compare([], wishes)['wishlist_summary']}

        checked = ledger.step(run_id, 'wishlist', verify_wishlist)
        wish_status, wish_error = checked['wishlist_check_status'], checked['wishlist_error']
        if scope=='wishlist_only':
            summary={**checked, 'scope':scope, 'sleep_guard':sleep_guard}
            ledger.finish_run(run_id, 'complete' if wish_status=='complete' else 'partial', summary)
            print(json.dumps({'run_id':run_id,'scope':scope,'status':wish_status,
                              'wishlist_summary':summary['wishlist_summary']},ensure_ascii=False))
            return
        ledger.mark_phase(run_id, 'discovery')
        wishes = live_wishes if live_wishes is not None else client.get('/api/wishlist?monitor=true').raise_for_status().json()
        events = {'new_deals': []}
        batches = []

        def discovery_step(name, work):
            def execute():
                start = len(batches)
                first_event = len(events['new_deals'])
                work(f'{run_id}:{name}')
                return {'batches':batches[start:], 'new_deals':events['new_deals'][first_event:]}
            start_b, start_e = len(batches), len(events['new_deals'])
            step = ledger.step(run_id, name, execute)
            batches[start_b:] = step['batches']
            events['new_deals'][start_e:] = step['new_deals']

        def discovery_plan():
            cursor = ledger.cursor()
            try:
                queue = client.get('/api/catalog-queue?summary_only=true').raise_for_status().json()
                read_saved = cursor % 2 == 1 and bool(queue.get('ready',queue.get('pending')))
                queue_error = False
            except (httpx.HTTPError, ValueError):
                read_saved, queue_error = False, True
            requests = plan(cursor)
            return {'cursor':cursor,'saved':read_saved,'queue_error':queue_error,
                    'queries':requests[:-1] if read_saved else requests,'promotions':promotion_plan(ledger,cursor)}

        chosen = ledger.step(run_id, 'plan', discovery_plan)
        if chosen['queue_error']:
            batches.append({'kind': 'saved_next_page', 'status': 'error'})

        def collect_saved(attempt_key):
            try:
                result=client.post('/api/catalog-queue/continue',json={'budget_seconds':45,'max_requests':100,'max_pages':3},
                                   headers={'Idempotency-Key':attempt_key}).raise_for_status().json()
                job_id=result.get('job_id')
                result=wait_job(client,result,'/api/catalog-queue/jobs/',60)
                audit = {}
                from .catalog_queue import CatalogQueue
                saved=CatalogQueue(runtime).batches(job_id=job_id) if job_id else []
                rows=[offer for batch in saved for offer in batch['offers']]
                if not saved and result.get('search_id'):
                    rows=client.get('/api/search/'+result['search_id']+'/catalog-prices').raise_for_status().json().get('offers',[])
                if rows:
                    findings = ledger.compare(rows, wishes, check_wishes=False)
                    audit = findings['discovery_by_source']
                    events['new_deals'].extend(findings['new_deals'])
                batches.append({'kind':'saved_next_page','discovery_by_source':audit,'status':result.get('status','complete'),'summary':result.get('pagination')})
            except Exception as error:
                batches.append({'kind':'saved_next_page','status':'error','error':type(error).__name__})

        if chosen['saved']:
            discovery_step('catalog', collect_saved)
        for index, request in enumerate(chosen['queries']):
            discovery_step(f'query-{index}',
                           lambda key: collect_queries(client, request, ledger, wishes, events, batches, attempt_key=key))

        def collect_promotions(request, attempt_key):
            started = time.monotonic()
            try:
                _, result = watched_job(client, '/api/promotion-scan-jobs/start', '/api/promotion-scan-jobs/', 110,
                                        request=request, attempt_key=attempt_key)
                fresh_events = ledger.compare(result.get('offers', []), wishes, check_wishes=False)
                events['new_deals'].extend(fresh_events['new_deals'])
                if result.get('status') == 'complete':
                    advance_promotion(ledger, request, result)
                batches.append({**{k: v for k, v in result.items() if k != 'offers'}, 'discovery_by_source': fresh_events['discovery_by_source']})
                if request['source'] == 'dixy' and result.get('status') == 'complete':
                    unused = request['max_requests'] - result.get('request_budget', {}).get('used', request['max_requests'])
                    followup = ledger.step(run_id, attempt_key+'-followup',
                        lambda: dixy_followup(result, request['budget_seconds'] - (time.monotonic() - started),
                                              unused, chosen['cursor']))
                    if followup:
                        collect_queries(client, followup, ledger, wishes, events, batches, native_only=True,
                                        attempt_key=attempt_key+'-followup')
            except Exception as e:
                batches.append({'sources': [request['source']], 'status': 'error', 'error': type(e).__name__})

        for index, request in enumerate(chosen['promotions']):
            discovery_step(f'promo-{index}', lambda key: collect_promotions(request,key))
        ledger.mark_phase(run_id, 'report')
        # Durable pending events survive a failure before this report is written.
        from .deal_report import publish, MOSCOW
        discovered = sorted(events['new_deals'], key=lambda o: (-o['discount_percent'], (checkout_prices(o, 1)['best_unit_rub'] or float('inf'))))
        report_id = 'deal-watch-' + datetime.fromisoformat(ledger.last_daily_run()['started_at']).astimezone(MOSCOW).strftime('%Y-%m-%d-%H%M%S')
        report_error = None
        try:
            report_url = publish(runtime, report_id, discovered, batches=batches)
        except (OSError, sqlite3.Error, ValueError) as error:
            report_url = None
            report_error = type(error).__name__
        ledger.sync_wishlist_events()
        events=ledger.pending()
        events['wishlist_summary']=checked['wishlist_summary']
        events['new_deals_report'] = report_url
        events['new_deals'].sort(key=lambda o: (-o['discount_percent'], (checkout_prices(o, 1)['best_unit_rub'] or float('inf'))))
        events['event_count'] = len(events['wishlist_events']) + len(events['new_deals']) + len(events.get('delivery_checks',[]))
        events['new_deals_this_check'] = [o['event_id'] for o in discovered]
        events.update(generated_at=now(), run_id=run_id, wishlist_count=wishes['counts']['wishlist'], batches=batches,
                      wishlist_check_status=wish_status, wishlist_error=wish_error, report_error=report_error, full_market=False,
                      sleep_guard=sleep_guard, wishlist_recovery=checked['wishlist_recovery'],
                      note='Новые для наблюдения предложения. Дата первого обнаружения не доказывает дату начала акции. Ограниченные запросы, не все товары всех магазинов.')
        status = 'partial' if report_error or wish_status != 'complete' or events['wishlist_summary']['unverified'] or any(
            b.get('status') not in {'ok','complete'} or b.get('tasks_not_completed') or b.get('stop_reason')
            or b.get('known_branches',0) > b.get('completed_promotion_feeds',0) for b in batches) else 'complete'
        summary = {'event_count':events['event_count'],'batches':len(batches),'wishlist_summary':events['wishlist_summary'],
                   'wishlist_check_status':wish_status,'wishlist_error':wish_error,'report_error':report_error,
                   'sleep_guard':sleep_guard,'wishlist_recovery':checked['wishlist_recovery'],'scope':scope,
                   'new_deals_this_check':len(discovered)}
        events['last_run'].update(status=status, finished_at=events['generated_at'], phase=None,
                                  wishlist_check_status=wish_status, sleep_guard=sleep_guard,
                                  wishlist_recovery=wishes.get('recovery'),
                                  summary=json.dumps(summary, ensure_ascii=False))
        if wish_status == 'complete':
            events['last_successful_run'] = {key:events['last_run'][key] for key in ('started_at','finished_at','status')}
        events['daily_check']=daily_check(events['last_run'])
        events['scheduled_check_overdue']=events['daily_check']['state']=='missed'
        path = Path(runtime) / 'deal-watch-latest.json'
        temp = path.with_suffix('.tmp')
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as out:
            json.dump(events, out, ensure_ascii=False, indent=2)
        temp.replace(path)
        ledger.finish_run(run_id, status, summary, advance_cursor=True)
        print(json.dumps({'event_count': events['event_count'], 'wishlist_events': len(events['wishlist_events']),
                          'new_deals': len(events['new_deals']), 'new_deals_this_check':len(discovered),
                          'run_id':run_id,'status':status,'result_file': str(path), 'wishlist_summary':events['wishlist_summary'], 'new_deals_report':report_url,
                          'full_market': False}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plan', action='store_true')
    parser.add_argument('--pending',action='store_true')
    parser.add_argument('--wishlist-only',action='store_true')
    parser.add_argument('--scheduled',action='store_true')
    parser.add_argument('--ack',nargs='+',default=[])
    parser.add_argument('--prepare-chat',nargs='+',default=[])
    args = parser.parse_args()
    runtime = ROOT / '.runtime'
    if args.pending:
        print(json.dumps(Ledger(runtime).pending(),ensure_ascii=False));return
    if args.ack:
        print(json.dumps(Ledger(runtime).acknowledge(args.ack),ensure_ascii=False));return
    if args.prepare_chat:
        attempt, *ids = args.prepare_chat
        if not ids:
            parser.error('--prepare-chat требует ключ попытки и ID событий')
        print(json.dumps(Ledger(runtime).prepare_chat(attempt,ids),ensure_ascii=False));return
    if args.plan:
        ledger = Ledger(runtime)
        print(json.dumps({'searches': plan(ledger.cursor()), 'promotion_feeds': promotion_plan(ledger, ledger.cursor())}, ensure_ascii=False))
        return
    if args.scheduled and args.wishlist_only:
        parser.error('--scheduled применяется ко всей ежедневной проверке')
    with watch_lock(runtime) as acquired:
        if not acquired:
            print(json.dumps({'status':'already_running', 'message':'Плановая проверка уже выполняется.'}, ensure_ascii=False))
            return
        if args.scheduled:
            last_run=Ledger(runtime).last_daily_run()
            clock=datetime.now(timezone.utc)
            if not scheduled_run_due(last_run, clock):
                print(json.dumps({'status':'scheduled_run_skipped', 'daily_check':daily_check(last_run, clock),
                                  'run_id':(last_run or {}).get('run_id')}, ensure_ascii=False))
                return
        with keep_awake() as sleep_guard:
            run(runtime, sleep_guard=sleep_guard, wishlist_only=args.wishlist_only, scheduled=args.scheduled)


if __name__ == '__main__':
    main()
