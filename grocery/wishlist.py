"""Durable wishlist, reviewed reports and token-scoped import from local reports."""
import asyncio
import hashlib
import json
import secrets
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError
from .jobs import AttemptKey, SearchJobs
from .models import Offer, SearchRequest, now
from .product_links import live_pyaterochka_url, live_magnit_url
from .normalize import assorted_product
from .selected_refresh import (REFRESH_SOURCES, context_equal, has_saved_x5_identity, magnit_store_type,
                               refresh, same_variant)
from .offer_state import (PRICE_MAX_AGE_SECONDS, STOCK_MAX_AGE_SECONDS, availability_observation, catalog_order_unavailable,
                          evidence_age, fresh_observation, observation, price_refresh_due_at)
from .discounts import legacy_globus_weight_price
from .lenta import PICKUP_CHANNEL as LENTA_PICKUP_CHANNEL, has_saved_exact_pickup_identity
from .magnolia import has_saved_pickup_identity
from .perekrestok import has_saved_retail_identity, perekrestok_access_retry_after
from .progress import current_progress, save_progress


WISHLIST_REQUEST_BUDGET = 6
WISHLIST_RETRY_SECONDS = 3600
STOCK_ONLY_BATCH_SIZE = 2
WISHLIST_RETAIL_STOCK = {
    ('magnit','magnit_in_store'): {'magnit_branch_search','magnit_branch_detail'},
    ('perekrestok','direct'): {'perekrestok_retail_feed_balance_state'},
    ('pyaterochka','direct'): {'x5_store_search','x5_store_detail'},
    ('magnolia','direct'): {'magnolia_pickup_card_unavailable'},
    ('magnolia','magnolia_online_pickup'): {'magnolia_pickup_card_unavailable'},
}


def tracks_retail_stock(offer):
    return (offer.get('store_context_verified')
            and (offer.get('source'),offer.get('sales_channel')) in WISHLIST_RETAIL_STOCK)


def saved_retail_stock(offer, status='not_checked', *, as_of=None):
    evidence = WISHLIST_RETAIL_STOCK.get((offer.get('source'),offer.get('sales_channel')), ())
    if not (tracks_retail_stock(offer) and offer.get('stock_observed_at') and offer.get('stock_evidence') in evidence):
        return {'state':'unknown','observed_at':None,'evidence':None}
    return availability_observation(offer, status, as_of=as_of)


def wishlist_stock(row, offer, *, as_of=None):
    saved = row.get('online_stock_check')
    if not saved:
        return saved_retail_stock(offer, row.get('check_status','not_checked'), as_of=as_of)
    stock = saved['last_confirmed']
    fresh = saved['outcome'] == 'confirmed' and fresh_observation(
        stock['observed_at'], max_age=STOCK_MAX_AGE_SECONDS, as_of=as_of)
    return {**stock, 'state':stock['reported_state'] if fresh else 'unknown', 'attempted_at':saved['checked_at']}


def wishlist_retail_pauses(engine, rows):
    from .background_maintenance import read_status
    from .perekrestok_progress import category_access_pause

    runtime = engine.transport.runtime
    current_pauses = read_status(runtime).get('source_paused_until',{})
    sources = {name for name,_ in WISHLIST_RETAIL_STOCK} | {'lenta'}
    pauses = {source:max(engine.catalog_queue.source_retry_after(source),current_pauses.get(source,0))
              for source in sources}
    pauses['perekrestok'] = max(pauses['perekrestok'],perekrestok_access_retry_after(runtime))
    branches = {str(store['id']) for row in rows if row['original']['source']=='perekrestok'
                and (store:=row['original'].get('store')) and store.get('id')}
    pauses.update((f'perekrestok:{store_id}',category_access_pause(engine,store_id)) for store_id in branches)
    return pauses


def due_wishlist_offers(selected, clock, pauses):
    prices, stock = [], []
    retry_after = []
    for row in selected:
        raw = row['current'] or row['original']
        if not isinstance(raw,dict):
            continue
        tracks_stock = tracks_retail_stock(raw)
        if not (tracks_stock or (raw.get('source'),raw.get('sales_channel'))==('lenta',LENTA_PICKUP_CHANNEL)):
            continue
        due = price_refresh_due_at(raw)
        price_tried = evidence_age(row.get('checked_at'), as_of=clock)
        last_status = row.get('check_status')
        retry_seconds = (PRICE_MAX_AGE_SECONDS if raw['source']=='magnolia' and last_status=='product_page_missing'
                         else WISHLIST_RETRY_SECONDS)
        price_paused = last_status!='refreshed' and price_tried is not None and 0<=price_tried<retry_seconds
        price_due = due is not None and due <= clock.timestamp() and not price_paused
        stock_due = False
        if not price_due and tracks_stock and raw['source']!='magnolia':
            availability = wishlist_stock(row,raw,as_of=clock)
            last_stock_attempt = row.get('online_stock_check') or {}
            stock_tried = evidence_age(last_stock_attempt.get('checked_at'),as_of=clock)
            stock_paused = (last_stock_attempt.get('outcome')!='confirmed' and stock_tried is not None
                            and 0 <= stock_tried < WISHLIST_RETRY_SECONDS)
            stock_due = availability['state']=='unknown' and not stock_paused
        if not (price_due or stock_due):
            continue
        try:
            offer = Offer.model_validate(raw)
        except ValidationError:
            continue
        if (not offer.store or not offer.store.address or None in (offer.store.latitude,offer.store.longitude)
                or assorted_product(offer.name) or (offer.price_basis=='package' and offer.amount is None)):
            continue
        if offer.source == 'magnit':
            if not (offer.id.isascii() and offer.id.isdigit() and magnit_store_type(offer)):
                continue
        elif offer.source=='perekrestok':
            if not has_saved_retail_identity(offer):
                continue
        elif offer.source=='pyaterochka':
            if not has_saved_x5_identity(offer):
                continue
        elif offer.source=='lenta':
            if not has_saved_exact_pickup_identity(offer):
                continue
        elif not has_saved_pickup_identity(offer):
            continue
        pause = max(pauses.get(offer.source,0),pauses.get(f'{offer.source}:{offer.store.id}',0))
        if pause>clock.timestamp():
            retry_after.append(pause)
            continue
        if price_due:
            prices.append((due, row['key'], row))
        else:
            # Once tried, a missing stock field waits behind rows with older check times.
            ages = [age for age in (evidence_age(availability['observed_at'], as_of=clock), stock_tried) if age is not None]
            stock.append((-min(ages, default=float('inf')), row['key'], row))
    ordered_prices, ordered_stock = sorted(prices), sorted(stock)
    ordered = ordered_prices or ordered_stock
    if not ordered:
        return [], min(retry_after, default=None)
    first = ordered[0][2]
    if first['original']['source']!='magnit':
        # An address selection and its exact card share the same request budget.
        return [first], None
    price_rows = [row for _,_,row in ordered_prices if row['original']['source']=='magnit'][:WISHLIST_REQUEST_BUDGET]
    stock_limit = min(WISHLIST_REQUEST_BUDGET-len(price_rows), STOCK_ONLY_BATCH_SIZE)
    stock_rows = [row for _,_,row in ordered_stock if row['original']['source']=='magnit'][:stock_limit]
    return price_rows + stock_rows, None


def key_of(o):
    return json.dumps([o['source'], str(o['id']), str((o.get('store') or {}).get('id') or ''), o.get('sales_channel','')],ensure_ascii=False,separators=(',',':'))


@lru_cache(maxsize=4096)
def reviewed_keys_for_offer(raw):
    from .product_identity import product_keys
    return tuple(product_keys(json.loads(raw)))


def deal_terms(o):
    promotion = o.get('quantity_promotion')
    quantity_terms = (promotion['price_rub'], promotion['minimum_quantity'],
                      bool(promotion.get('requires_loyalty')), promotion.get('bundle_total_rub'),
                      promotion.get('valid_until')) if promotion else None
    by_weight = o.get('weight_promotion')
    weight_terms = (by_weight['price_rub_per_kg'],by_weight['minimum_weight_g']) if by_weight else None
    return (o.get('price_rub'), o.get('regular_price_rub'), bool(o.get('requires_loyalty')),
            o.get('applied_min_quantity'), quantity_terms, weight_terms)


def matches_selected_deal(selected, offer):
    return (not legacy_globus_weight_price(selected) and not legacy_globus_weight_price(offer)
            and selected.get('price_basis','package') == offer.get('price_basis','package')
            and deal_terms(selected) == deal_terms(offer))


def recent_unchanged_magnit_check(row, clock):
    current = row.get('current')
    if not (current and row['check_status']=='refreshed' and current.get('source')=='magnit'
            and current.get('sales_channel')=='magnit_in_store' and key_of(current)==row['key']
            and matches_selected_deal(row.get('selected_offer') or row['original'],current)):
        return False
    stock = wishlist_stock(row,current,as_of=clock)
    return (stock['state']=='available' and stock['evidence']=='magnit_branch_detail'
            and stock['observed_at']==current.get('observed_at')
            and observation(current,'refreshed',as_of=clock,stock=stock)['price_fresh'])


def selected_promotion(offer):
    return bool(not offer.get('price_is_reference_only') and not legacy_globus_weight_price(offer) and (
        (offer.get('regular_price_rub') or 0) > offer['price_rub']
        or offer.get('quantity_promotion') or offer.get('weight_promotion') or offer.get('applied_min_quantity')
        or offer.get('requires_loyalty')))


class Wishlist:
    def __init__(self, runtime):
        self.path=Path(runtime)/'wishlist.sqlite3'
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, token TEXT NOT NULL, data TEXT NOT NULL, imported_at TEXT, revision REAL DEFAULT 0)')
            db.execute('CREATE TABLE IF NOT EXISTS products(key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS selection_history(id INTEGER PRIMARY KEY, key TEXT, before TEXT, after_version INTEGER, changed_at TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS removed_deals(id TEXT PRIMARY KEY,event TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS report_offers(report_id TEXT, key TEXT, offer TEXT NOT NULL, PRIMARY KEY(report_id,key))')
            # Initialise versions without changing a single existing decision.
            db.execute("""
                UPDATE products SET data=json_set(data,'$.version',0,'$.selection_revision',0)
                WHERE json_type(data,'$.version') IS NULL
            """)
        self.path.chmod(0o600)

    def register(self, report_id, offers, title, *, defer_choices=False):
        with closing(sqlite3.connect(self.path)) as db,db:
            old=db.execute('SELECT token FROM reports WHERE id=?',(report_id,)).fetchone()
            token=old[0] if old else secrets.token_urlsafe(32)
            prior=db.execute('SELECT data FROM reports WHERE id=?',(report_id,)).fetchone()
            data={**(json.loads(prior[0]) if prior else {}),'id':report_id,'title':title,'offers':[] if defer_choices else offers,'defer_choices':defer_choices,'registered_at':now()}
            db.execute('INSERT INTO reports(id,token,data) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data', (report_id,token,json.dumps(data,ensure_ascii=False)))
            db.execute('DELETE FROM report_offers WHERE report_id=?', (report_id,))
            if defer_choices:
                db.executemany('INSERT OR REPLACE INTO report_offers VALUES(?,?,?)',
                               ((report_id, key_of(o), json.dumps(o, ensure_ascii=False)) for o in offers))
            else:
                for offer in offers:
                    self._add_pending(db, offer, report_id)
        return token

    @staticmethod
    def _add_pending(db, offer, report_id):
        key = key_of(offer)
        data = {'key': key, 'id': hashlib.sha256(key.encode()).hexdigest()[:24],
                'disposition': 'pending', 'original': offer, 'current': None,
                'check_status': 'not_checked', 'checked_at': None, 'report_id': report_id,
                'saved_at': now(), 'version': 0, 'selection_revision': 0}
        db.execute('INSERT OR IGNORE INTO products VALUES(?,?)', (key, json.dumps(data, ensure_ascii=False)))

    def report_choices(self, report_id):
        with closing(sqlite3.connect(self.path)) as db:
            report = db.execute('SELECT data FROM reports WHERE id=?', (report_id,)).fetchone()
            if report is None:
                return None
            data = json.loads(report[0])
            if data.get('defer_choices'):
                rows = db.execute("SELECT p.key,json_extract(p.data,'$.disposition'),json_extract(p.data,'$.version') "
                                  "FROM products p JOIN report_offers r ON p.key=r.key WHERE r.report_id=?", (report_id,))
                return {key: {'disposition': state, 'version': version} for key, state, version in rows}
            keys = [key_of(o) for o in data['offers']]
            rows = db.execute("SELECT key, json_extract(data,'$.disposition'), json_extract(data,'$.version') "
                              "FROM products WHERE key IN (SELECT value FROM json_each(?))", (json.dumps(keys),))
            return {key: {'disposition': disposition, 'version': version} for key, disposition, version in rows}

    def valid_token(self, report_id, token):
        with closing(sqlite3.connect(self.path)) as db:
            r=db.execute('SELECT token FROM reports WHERE id=?',(report_id,)).fetchone()
        return bool(r and secrets.compare_digest(r[0],token))

    def selected(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [json.loads(data) for data, in db.execute("SELECT data FROM products WHERE json_extract(data,'$.disposition')='wishlist'")]

    def monitor_view(self, *, include_items=True):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN')
            selected = ([json.loads(data) for data, in db.execute(
                "SELECT data FROM products WHERE json_extract(data,'$.disposition')='wishlist'")] if include_items else [])
            originals = db.execute("""
                SELECT json_object('source',json_extract(data,'$.original.source'),'id',json_extract(data,'$.original.id'),
                    'name',json_extract(data,'$.original.name'),'price_rub',json_extract(data,'$.original.price_rub'),
                    'catalog_product_id',json_extract(data,'$.original.catalog_product_id'),
                    'brand',json_extract(data,'$.original.brand'),'gtin',json_extract(data,'$.original.gtin'),
                    'gtin_verified',COALESCE(json_extract(data,'$.original.gtin_verified'),0),
                    'amount',json_extract(data,'$.original.amount'),
                    'amount_unit',COALESCE(json_extract(data,'$.original.amount_unit'),'unknown'),
                    'price_basis',COALESCE(json_extract(data,'$.original.price_basis'),'package'))
                FROM products WHERE json_extract(data,'$.disposition') IN ('archive','wishlist')
            """)
            reviewed = {key for raw, in originals for key in reviewed_keys_for_offer(raw)}
        return {'items':selected,'reviewed_keys':sorted(reviewed)}

    def view(self, *, keys=None):
        from .field_feedback import FieldFeedback,shelf_assessment
        feedback=FieldFeedback(self.path.parent);states=feedback.states()
        with closing(sqlite3.connect(self.path)) as db:
            if keys is None:
                data = db.execute('SELECT data FROM products')
                reports = [{'id':r[0],'title':json.loads(r[1])['title'],'imported_at':r[2]}
                           for r in db.execute('SELECT id,data,imported_at FROM reports')]
            else:
                data = db.execute('SELECT data FROM products WHERE key IN (SELECT value FROM json_each(?))',
                                  (json.dumps(list(keys)),))
                reports = []
            rows = [json.loads(raw) for raw, in data]
        from .catalog_labels import supports_product_fields
        label_targets = []
        for row in rows:
            slot = "current" if row["current"] else "original"
            offer = row[slot]
            if supports_product_fields(offer.get("source"),offer.get("sales_channel","direct")):
                try:
                    label_targets.append((offer, Offer.model_validate(offer)))
                except ValidationError:
                    continue
        if label_targets:
            from .catalog_labels import apply_product_labels
            resolved = apply_product_labels(self.path.parent, [offer for _, offer in label_targets])
            for (raw, original), offer in zip(label_targets, resolved, strict=True):
                if offer is not original:
                    raw.update(nutrition=offer.nutrition.model_dump(), metrics=offer.metrics)
        for row in rows:
            o=row['current'] or row['original']
            store_id=(o.get('store') or {}).get('id')
            row['product_url']=o.get('url')
            if store_id and o['source']=='pyaterochka':
                row['product_url']=live_pyaterochka_url(o['id'],store_id)
            elif store_id and o['source']=='magnit':
                row['product_url']=live_magnit_url(o['id'],store_id,SearchRequest(query='товар'))
            current = row['current']
            original = row['original']
            comparable = (current and not current.get('price_is_reference_only')
                          and not legacy_globus_weight_price(original) and not legacy_globus_weight_price(current)
                          and current.get('price_basis','package') == original.get('price_basis','package'))
            row['change_rub']=round(current['price_rub']-original['price_rub'],2) if comparable else None
            if legacy_globus_weight_price(o):
                row['weighted_rate_unverified']=True
            if legacy_globus_weight_price(original):
                row['original_weighted_rate_unverified']=True
            stock = wishlist_stock(row, o) if tracks_retail_stock(o) else None
            row['observation']=observation(o,row['check_status'],row['checked_at'],stock=stock)
            if stock and (reported := stock.get('reported_state')):
                label = {'available':'Доступен в каталоге филиала','unavailable':'Недоступен в каталоге филиала'}[reported]
                stock['label'] = label if stock['state']!='unknown' else 'Прошлая проверка: '+label.lower()
            row['field_feedback']=feedback.for_offer(o,states)
            row['shelf_assessment']=shelf_assessment(o)
            selected = row.get('selected_offer') or row['original']
            row['recommendation_eligible']=(row['observation']['price_fresh'] and not o.get('price_is_reference_only')
                and not catalog_order_unavailable(row['observation'].get('catalog_availability'))
                and not (row['field_feedback'] or {}).get('blocks_recommendation')
                and (row['disposition'] != 'wishlist' or not selected_promotion(selected) or matches_selected_deal(selected, o)))
        return {'items':rows,'reports':reports,'counts':{s:sum(r['disposition']==s for r in rows) for s in ['wishlist','archive','pending']},'generated_at':now()}

    def import_selection(self, report_id, token, selected, revision, versions=None):
        if not self.valid_token(report_id,token):raise ValueError('Неверный ключ переноса')
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            raw,previous=db.execute('SELECT data,revision FROM reports WHERE id=?',(report_id,)).fetchone()
            if revision < previous:return {'status':'superseded'}
            report=json.loads(raw)
            if report.get('defer_choices'):raise ValueError('В этой таблице выбор сохраняется по одному товару')
            known={key_of(o):o for o in report['offers']}
            if not set(selected).issubset(known):raise ValueError('Неизвестные товары в подборке')
            conflicts=[];changed=0
            for k in known:
                row=json.loads(db.execute('SELECT data FROM products WHERE key=?',(k,)).fetchone()[0])
                desired='wishlist' if k in selected else 'archive'
                if desired==row['disposition']:continue
                if revision<=row.get('selection_revision',0) or (row.get('versioned_choice') and versions is None) or (versions is not None and versions.get(k)!=row.get('version',0)):
                    conflicts.append(k);continue
                before=json.dumps(row,ensure_ascii=False)
                if desired=='wishlist':row['selected_offer']=known[k]
                row.update(disposition=desired,version=row.get('version',0)+1,selection_revision=revision)
                if versions is not None:row['versioned_choice']=True
                db.execute('INSERT INTO selection_history(key,before,after_version,changed_at) VALUES(?,?,?,?)',(k,before,row['version'],now()))
                db.execute('UPDATE products SET data=? WHERE key=?',(json.dumps(row,ensure_ascii=False),k))
                changed+=1
            db.execute('UPDATE reports SET imported_at=?,revision=? WHERE id=?',(now(),revision,report_id))
        actual=[r for r in self.view()['items'] if r['key'] in known]
        return {'status':'conflict' if conflicts else 'saved','conflicts':conflicts,'changed':changed,
                'selected':sum(r['disposition']=='wishlist' for r in actual),'archived':sum(r['disposition']=='archive' for r in actual),'saved_at':now()}

    def set_choice(self,key,disposition,version,reason=None,report_id=None):
        if disposition not in {'wishlist','archive','pending'}:raise ValueError('Неизвестное состояние')
        if reason not in {None,'not_today','avoid_product','bad_offer','bought'}:raise ValueError('Неизвестная причина')
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT data FROM products WHERE key=?',(key,)).fetchone()
            if not raw and report_id:
                offer = db.execute('SELECT offer FROM report_offers WHERE report_id=? AND key=?', (report_id,key)).fetchone()
                if offer:
                    self._add_pending(db, json.loads(offer[0]), report_id)
                    raw = db.execute('SELECT data FROM products WHERE key=?',(key,)).fetchone()
            if not raw:raise ValueError('Товар не найден')
            row=json.loads(raw[0])
            if row.get('version',0)!=version:raise ValueError('Выбор уже изменён в другой вкладке. Загрузите последнюю версию.')
            if disposition=='wishlist' and row['disposition']!='wishlist':
                baseline=(row.get('current') if row['disposition']=='archive' else None) or row['original']
                if report_id:
                    offered=db.execute('SELECT offer FROM report_offers WHERE report_id=? AND key=?',(report_id,key)).fetchone()
                    if offered:baseline=json.loads(offered[0])
                    else:
                        report=db.execute('SELECT data FROM reports WHERE id=?',(report_id,)).fetchone()
                        if report:
                            baseline=next((o for o in json.loads(report[0])['offers'] if key_of(o)==key),baseline)
                row['selected_offer']=baseline
            row.update(disposition=disposition,archive_reason=reason,version=version+1,selection_revision=time.time()*1000,versioned_choice=True)
            db.execute('INSERT INTO selection_history(key,before,after_version,changed_at) VALUES(?,?,?,?)',(key,raw[0],row['version'],now()))
            db.execute('UPDATE products SET data=? WHERE key=?',(json.dumps(row,ensure_ascii=False),key))
        return row

    def undo(self,key,version):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            found=db.execute('SELECT data FROM products WHERE key=?',(key,)).fetchone()
            if not found:raise ValueError('Товар не найден')
            row=json.loads(found[0])
            prior=db.execute('SELECT before FROM selection_history WHERE key=? AND after_version=? ORDER BY id DESC LIMIT 1',(key,version)).fetchone()
            if row.get('version',0)!=version or not prior:raise ValueError('Отмена устарела или нет предыдущего выбора')
            before=json.loads(prior[0]);raw=json.dumps(row,ensure_ascii=False)
            for field in ('disposition','archive_reason','selected_offer'):row[field]=before.get(field)
            row.update(version=version+1,selection_revision=time.time()*1000)
            db.execute('INSERT INTO selection_history(key,before,after_version,changed_at) VALUES(?,?,?,?)',(key,raw,row['version'],now()))
            db.execute('UPDATE products SET data=? WHERE key=?',(json.dumps(row,ensure_ascii=False),key))
        return row

    def update_check(self, key, current, status, stamp, expected_version=None, *, preserve_choices=False,
                     background_fields=False):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT data FROM products WHERE key=?',(key,)).fetchone()[0]
            row=json.loads(raw)
            if expected_version is not None and expected_version!=row['version']:return False
            last_attempt = max(row.get('checked_at') or '', (row.get('online_stock_check') or {}).get('checked_at') or '')
            if stamp < last_attempt:return False
            selected=row.get('selected_offer') or row['original']
            if current and key_of(current)!=key:
                status,current='identity_changed',None
            if current and status in {'refreshed','unavailable','availability_only'}:
                try:
                    context = selected.get('store') or {}
                    exact_scope = bool(selected.get('catalog_verified_address') or
                                       (context.get('address') and context.get('latitude') is not None
                                        and context.get('longitude') is not None))
                    # Older reports can carry the branch ID without a display name or coordinates.
                    def stored_offer(value):
                        store = value.get('store')
                        return Offer.model_validate({**value,'store':{'name':'',**store} if store else None})
                    old_offer,new_offer=stored_offer(selected),stored_offer(current)
                    if exact_scope and not context_equal(old_offer,new_offer):
                        status,current='context_changed',None
                    elif not same_variant(old_offer,new_offer):
                        status,current='identity_changed',None
                except ValueError:
                    status,current='invalid_saved_offer',None
            previous = row['current'] or row['original']
            if scoped_retail := tracks_retail_stock(previous):
                stock = saved_retail_stock(current, as_of=datetime.fromisoformat(stamp)) if current else {}
                stock_confirmed = stock.get('state') in {'available', 'unavailable'}
                last_stock = stock if stock_confirmed else wishlist_stock(row, previous)
                row['online_stock_check'] = {
                    'checked_at':stamp, 'outcome':'confirmed' if stock_confirmed else 'unconfirmed',
                    'last_confirmed':{field:last_stock.get(field) for field in ('observed_at','reported_state','evidence')},
                }
            if scoped_retail and (background_fields or status=='availability_only'):
                # A scoped response can confirm stock while withholding a price. Keep the two clocks separate.
                priced = current and observation(current,status)['price_observation_fresh']
                if not priced:
                    price_due = price_refresh_due_at(previous)
                    if not background_fields or (price_due is not None and price_due <= datetime.fromisoformat(stamp).timestamp()):
                        row['check_status'] = status if current is None else 'unconfirmed'
                        row['checked_at'] = stamp
                    db.execute('UPDATE products SET data=? WHERE key=?',(json.dumps(row,ensure_ascii=False),key))
                    if stock_confirmed:
                        return 'availability_only'
                    return status if current is None else 'unconfirmed'
            observed = observation(current, status)
            archived = False
            unavailable = status == 'unavailable' and (observed['state'] == 'unavailable'
                or catalog_order_unavailable(observed.get('catalog_availability')))
            changed = (status == 'refreshed' and observed['price_fresh']
                       and not current.get('price_is_reference_only') and (current.get('price_rub') or 0) > 0
                       and not matches_selected_deal(selected, current))
            if (not preserve_choices and row['disposition']=='wishlist' and selected_promotion(selected)
                    and (unavailable or changed) and key_of(current)==key
                    and (current.get('store_context_verified') or current.get('catalog_context_verified'))):
                event_id=uuid.uuid4().hex
                row.update(disposition='archive',archive_reason='bad_offer',version=row['version']+1,
                           selection_revision=time.time()*1000,versioned_choice=True)
                db.execute('INSERT INTO selection_history(key,before,after_version,changed_at) VALUES(?,?,?,?)',(key,raw,row['version'],stamp))
                fields=('price','discount','card','applied_quantity','quantity_terms','weight_terms')
                changes=[name for name,old,new in zip(fields,deal_terms(selected),deal_terms(current)) if old!=new]
                event={'event_id':event_id,'kind':'selection_removed','previous':selected,'original':row['original'],
                       'current':current,'checked_at':stamp,'reason':'unavailable' if unavailable else 'terms_changed',
                       'changes':changes,'key':key}
                db.execute('INSERT INTO removed_deals VALUES(?,?)',(event_id,json.dumps(event,ensure_ascii=False)))
                archived = True
            if current:row['current']=current
            row['check_status']=status;row['checked_at']=stamp
            db.execute('UPDATE products SET data=? WHERE key=?',(json.dumps(row,ensure_ascii=False),key))
            return ('archived_unavailable' if unavailable else 'archived_terms_changed') if archived else status

    async def check(self, engine, *, preserve_choices=False, keys=None, compact=False, due_prices=False,
                    reuse_recent_checks=False):
        selected = [row for row in self.selected() if keys is None or row['key'] in keys]
        progress=current_progress.get()
        if due_prices and 'wishlist_checkpoint' not in (progress or {}):
            clock = datetime.now(timezone.utc)
            selected,_ = due_wishlist_offers(selected,clock,wishlist_retail_pauses(engine,selected))
        checkpoint=(progress if progress is not None else {}).setdefault('wishlist_checkpoint',{
            'versions':{row['key']:row['version'] for row in selected},'attempted':{},'retried':{}})
        versions=checkpoint['versions']
        attempted=checkpoint['attempted']
        recovered=checkpoint['retried']
        if due_prices:
            started = datetime.fromisoformat(checkpoint.setdefault('started_at',now()))
            for row in selected:
                checked_age = evidence_age(row.get('checked_at'), as_of=started)
                stock = row.get('online_stock_check') or {}
                stock_age = evidence_age(stock.get('checked_at'), as_of=started)
                if row['version']!=versions.get(row['key']):
                    continue
                # The row can commit immediately before the job checkpoint is persisted.
                if stock_age is not None and stock_age<=0 and stock['outcome']=='confirmed' and row['check_status']=='unconfirmed':
                    attempted.setdefault(row['key'],'availability_only')
                elif checked_age is not None and checked_age<=0:
                    attempted.setdefault(row['key'],row['check_status'])
                elif stock_age is not None and stock_age<=0:
                    attempted.setdefault(row['key'],'availability_only' if stock['outcome']=='confirmed' else 'unconfirmed')
        deadline=time.monotonic()+min(280,(progress or {}).get('deadline',time.time()+300)-time.time()-2)
        if progress is not None:
            progress['phase']='wishlist_check'
        if reuse_recent_checks:
            clock = datetime.now(timezone.utc)
            for row in selected:
                key = row['key']
                if key not in attempted and row['version']==versions.get(key) and recent_unchanged_magnit_check(row,clock):
                    attempted[key] = 'reused_recent'
        if save:=save_progress.get():
            save()
        await self._check_rows(engine,[row for row in selected if row['version']==versions.get(row['key'])
                                       and row['key'] not in attempted],deadline,preserve_choices,
                               attempted=attempted,due_prices=due_prices)
        recovery_rows = []
        clock = datetime.now(timezone.utc)
        for row in self.selected():
            status = attempted.get(row['key'])
            if row['version'] != versions.get(row['key']) or not status:
                continue
            if status in {'error','budget_exhausted','not_checked_budget'}:
                recovery_rows.append(row)
            elif status=='reused_recent' and not recent_unchanged_magnit_check(row,clock):
                recovery_rows.append(row)
            elif (status in {'refreshed','unavailable'} and
                    observation(row['current'], status)['state'] == 'stale'):
                recovery_rows.append(row)
        # Retry exact saved identities once, while preserving the original job budget.
        recovery_deadline = min(deadline, time.monotonic() + 55)
        pending_retry=[row for row in recovery_rows if row['key'] not in recovered]
        if not due_prices and pending_retry and recovery_deadline - time.monotonic() > 3:
            await self._check_rows(engine,pending_retry,recovery_deadline,preserve_choices,
                                   mark_skipped=False,attempted=recovered)
        view = self.view(keys=versions if compact else None)
        if compact:
            view['reviewed_keys'] = self.monitor_view(include_items=False)['reviewed_keys']
        recovery = {
            'needed':len(set(recovered)|{row['key'] for row in recovery_rows}),
            'retried':len(recovered),
            'resolved':sum(row['key'] in recovered and recovered[row['key']] in {'refreshed','unavailable'}
                           and row['observation']['state'] in {'fresh','no_discount','unavailable'}
                           for row in view['items']),
        }
        selected_keys=set(versions)
        outcomes=dict.fromkeys(versions,'selection_changed')
        for row in view['items']:
            key=row['key']
            if key not in selected_keys:
                continue
            status=recovered.get(key,attempted.get(key,'not_checked'))
            if status=='selection_changed' or (row['version']!=versions[key]
                    and (row['disposition']=='wishlist' or status=='reused_recent')):
                status='selection_changed'
            elif status=='reused_recent' and not recent_unchanged_magnit_check(row,datetime.now(timezone.utc)):
                status='unconfirmed'
            elif status in {'refreshed','unavailable'} and row['observation']['state'] not in {'fresh','no_discount','unavailable'}:
                status='unconfirmed'
            outcomes[key]=status
        archived=sum(value in {'archived_unavailable','archived_terms_changed'} for value in outcomes.values())
        read=archived+sum(value in {'refreshed','unavailable','reused_recent'} for value in outcomes.values())
        summary={'selected_at_start':len(versions),'read':read,'unverified':len(versions)-read,
                 'archived':archived,'outcomes':outcomes}
        if reuse_recent_checks:
            summary['reused_recent'] = sum(value=='reused_recent' for value in outcomes.values())
        if due_prices:
            summary.update(price_read=0, availability_read=0)
            for row in view['items']:
                key = row['key']
                if key not in attempted or row['version']!=versions[key]:
                    continue
                evidence = row['observation']
                price_age = evidence_age(evidence['price_observed_at'], as_of=started)
                summary['price_read'] += bool(evidence['price_observation_fresh'] and price_age is not None and price_age<=0)
                if (catalog := evidence.get('catalog_availability')) and catalog['state'] in {
                        'available','unavailable','temporarily_unavailable'}:
                    stock_age = evidence_age(catalog['observed_at'], as_of=started)
                    summary['availability_read'] += bool(catalog['fresh'] and stock_age is not None and stock_age<=0)
                    continue
                if not tracks_retail_stock(row['current'] or row['original']):
                    continue
                stock = evidence['availability_observation']
                stock_age = evidence_age(stock['observed_at'], as_of=started)
                summary['availability_read'] += bool(stock['state']!='unknown' and stock_age is not None and stock_age<=0)
        return {'status':'complete','resumed':bool((progress or {}).get('resumed')),
                'recovery':recovery,'check_summary':summary,**view}

    async def _check_rows(self, engine, selected, deadline, preserve_choices, *, mark_skipped=True,
                          attempted=None,due_prices=False):
        groups={}
        if attempted is None:
            attempted={}
        def remember(key,status):
            attempted[key]=status
            if save:=save_progress.get():
                save()
        for r in selected:groups.setdefault(r['original']['source'],[]).append(r)
        for source,rows in groups.items():
            access_stopped = False
            batch_size = 1 if due_prices else 20
            for offset in range(0,len(rows),batch_size):
                chunk=rows[offset:offset+batch_size]
                remaining=deadline-time.monotonic()
                if remaining<=3 or access_stopped:
                    if mark_skipped:
                        skipped = 'network_blocked' if access_stopped else 'not_checked_budget'
                        for row in chunk:
                            # Unsent requests do not invalidate independently observed stock or prices.
                            if not due_prices:
                                self.update_check(row['key'],None,skipped,now(),row['version'])
                            remember(row['key'],skipped)
                    continue
                request=SearchRequest(query='Желаемое',sources=[source],allow_loyalty=True)
                if source in REFRESH_SOURCES:
                    valid = []
                    for row in chunk:
                        try:
                            offer = Offer.model_validate(row['current'] or row['original'])
                        except ValidationError:
                            self.update_check(row['key'],None,'invalid_saved_offer',now(),row['version'])
                            remember(row['key'],'invalid_saved_offer')
                            continue
                        valid.append((row, offer))
                    if not valid:
                        continue
                    try:
                        options = ({'magnit_independent_fields':True,'lenta_exact_only':True} if due_prices else {})
                        result=await refresh(engine,[offer for _,offer in valid],request,
                                             budget_seconds=min(remaining,110),**options)
                        items=result['items']
                    except (httpx.HTTPError,TimeoutError,ValueError,RuntimeError,OSError):
                        items=[]
                    if (source=='globus' or due_prices) and any(item['status']=='network_blocked' for item in items):
                        access_stopped = True
                    for index,(row,_) in enumerate(valid):
                        item=items[index] if index<len(items) else {'status':'error','checked_at':now()}
                        current=item.get('current');status=item['status']
                        # Missing/error responses do not establish absence or expiry.
                        if status=='unavailable' and current is None:status='unconfirmed'
                        saved=self.update_check(row['key'],current,status,item['checked_at'],row['version'],
                                                preserve_choices=preserve_choices, background_fields=due_prices)
                        remember(row['key'],saved or 'selection_changed')
                else:
                    for row in chunk:
                        self.update_check(row['key'],None,'not_supported',now(),row['version'])
                        remember(row['key'],'not_supported')
        return attempted


class ImportedSelection(BaseModel):
    selected:list[str]=Field(max_length=1000)
    revision:float=Field(gt=0)
    versions:dict[str,int]|None=None

class Choice(BaseModel):
    report_id:str|None=None
    key:str
    version:int=Field(ge=0)
    disposition:str='wishlist'
    reason:str|None=None


class WishlistRefreshRequest(SearchRequest):
    preserve_choices: bool = False
    keys: tuple[str, ...] | None = None
    compact: bool = Field(default=False,exclude_if=lambda value: not value)
    due_prices: bool = Field(default=False,exclude_if=lambda value: not value)
    reuse_recent_checks: bool = Field(default=False,exclude_if=lambda value: not value)


class WishlistRefreshScope(BaseModel):
    keys: set[str] = Field(min_length=1, max_length=50)


def install(app,engine):
    state=Wishlist(engine.transport.runtime)
    jobs=SearchJobs(lambda request:state.check(engine, preserve_choices=request.preserve_choices,
                                               keys=request.keys, compact=request.compact,due_prices=request.due_prices,
                                               reuse_recent_checks=request.reuse_recent_checks),
                    capacity=1,ttl_seconds=900,storage_path=engine.transport.runtime/'wishlist-jobs.sqlite3',
                    resume_model=WishlistRefreshRequest,diagnostics_path=engine.transport.runtime/'wishlist-job-errors.json')
    app.state.wishlist=state
    app.state.wishlist_jobs=jobs

    @app.get('/wishlist',response_class=HTMLResponse)
    async def page():return HTMLResponse(Path(__file__).with_name('wishlist.html').read_text(),headers={'Cache-Control':'no-store'})

    @app.get('/api/wishlist')
    async def view(monitor:bool=False,include_items:bool=True):
        return state.monitor_view(include_items=include_items) if monitor else state.view()

    @app.get('/api/wishlist/reports/{report_id}/choices')
    async def choices(report_id: str):
        rows = state.report_choices(report_id)
        if rows is None:
            raise HTTPException(404, 'Подборка не найдена')
        return JSONResponse(rows, headers={'Cache-Control': 'no-store'})

    @app.get('/wishlist/map',response_class=HTMLResponse)
    async def map_page():
        return HTMLResponse(Path(__file__).with_name('wishlist-map.html').read_text(), headers={'Cache-Control':'no-store'})

    @app.get('/api/wishlist/stores')
    async def mapped_stores():
        from .coverage import coverage_inventory
        from .wishlist_map import store_map
        from .catalog_progress import CatalogProgress
        from .field_feedback import FieldFeedback
        runtime=engine.transport.runtime
        result=store_map(state.view(), coverage_inventory(engine.sources(), observations=engine.coverage_journal.data,
                                                          runtime=runtime),
            depths=CatalogProgress(runtime).rows(),field_states=FieldFeedback(runtime).states())
        return JSONResponse(result, headers={'Cache-Control':'no-store'})

    @app.get('/wishlist/map/streets')
    async def map_streets():
        return Response(Path(__file__).with_name('static').joinpath('home-streets.geojson').read_text(),
                        media_type='application/geo+json', headers={'Cache-Control':'public, max-age=86400'})

    @app.options('/api/wishlist/import/{report_id}/{token}')
    async def preflight(report_id:str,token:str):
        if not state.valid_token(report_id,token):raise HTTPException(403,'Неверный ключ переноса')
        return Response(status_code=204)

    @app.post('/api/wishlist/import/{report_id}/{token}')
    async def transfer(report_id:str,token:str,body:ImportedSelection):
        try:return state.import_selection(report_id,token,body.selected,body.revision,body.versions)
        except ValueError as e:raise HTTPException(400,str(e)) from None

    @app.patch('/api/wishlist/choice')
    async def choice(body:Choice):
        try:return state.set_choice(body.key,body.disposition,body.version,body.reason,body.report_id)
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.post('/api/wishlist/undo')
    async def undo(body:Choice):
        try:return state.undo(body.key,body.version)
        except ValueError as e:raise HTTPException(409,str(e)) from None

    @app.post('/api/wishlist/refresh')
    async def start(preserve_choices: bool = False, compact:bool=False, reuse_recent_checks:bool=False,
                    scope: WishlistRefreshScope | None = None, attempt_key:AttemptKey=None):
        request = WishlistRefreshRequest(query='Желаемое', budget_seconds=300, max_requests=1000,
                                         preserve_choices=preserve_choices, keys=tuple(sorted(scope.keys)) if scope else None,
                                         compact=compact,reuse_recent_checks=reuse_recent_checks)
        return await jobs.start_http(request, attempt_key=attempt_key)

    # Keep the existing request and attempt fingerprint while refreshing both observations.
    @app.post('/api/wishlist/refresh-due-prices')
    async def start_due_prices(attempt_key:AttemptKey=None):
        request = WishlistRefreshRequest(query='Желаемое',budget_seconds=45,max_requests=WISHLIST_REQUEST_BUDGET,
                                         preserve_choices=True,compact=True,due_prices=True)
        try:
            existing = jobs.attempt_job(request,attempt_key)
        except ValueError as error:
            raise HTTPException(409,str(error)) from error
        if not existing:
            clock = datetime.now(timezone.utc)
            selected = state.selected()
            due, retry_after = due_wishlist_offers(selected,clock,wishlist_retail_pauses(engine,selected))
            if not due:
                return {'status':'backoff','retry_after':retry_after} if retry_after else {'status':'not_due'}
        return await jobs.start_http(request,attempt_key=attempt_key)

    @app.get('/api/wishlist/jobs/{job_id}')
    async def poll(job_id:str):return await jobs.poll(job_id,wait_seconds=5)
    return jobs
