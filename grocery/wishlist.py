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
from .normalize import ambiguous_amount
from .selected_refresh import (BACKGROUND_STOCK_EVIDENCE, REFRESH_SOURCES, refresh, context_equal,
                               same_variant, magnit_store_type)
from .lenta import PICKUP_CHANNEL, has_exact_pickup_card
from .publisher_backoff import publisher_retry_after
from .offer_state import (STOCK_MAX_AGE_SECONDS, availability_observation, evidence_age, fresh_observation,
                          observation, price_refresh_due_at)
from .progress import current_progress, save_progress


def key_of(o):
    return json.dumps([o['source'], str(o['id']), str((o.get('store') or {}).get('id') or ''), o.get('sales_channel','')],ensure_ascii=False,separators=(',',':'))


def saved_online_stock(row, offer, *, as_of=None):
    check = row.get('background_check')
    if not check or (offer.get('stock_observed_at') or '') > check['checked_at']:
        return None
    last = check['last_confirmed_stock']
    fresh = check['stock_confirmed'] and fresh_observation(
        last['observed_at'],max_age=STOCK_MAX_AGE_SECONDS,as_of=as_of)
    return {**last,'state':last['reported_state'] if fresh else 'unknown','attempted_at':check['checked_at']}


def due_price_pauses(runtime):
    from .background_maintenance import read_status

    pauses = read_status(runtime).get('source_paused_until', {})
    return {source: max(pauses.get(source, 0), publisher_retry_after(runtime, source))
            for source in ('magnit', 'lenta')}


def next_due_price_check(rows, clock, paused):
    due = []
    for row in rows:
        raw = row['current'] or row['original']
        source, channel = raw.get('source'), raw.get('sales_channel')
        if ((source, channel) not in {('magnit', 'magnit_in_store'), ('lenta', PICKUP_CHANNEL)}
                or paused.get(source, 0) > clock.timestamp()):
            continue
        try:
            offer = Offer.model_validate(raw)
        except ValidationError:
            continue
        if (not offer.store_context_verified or not offer.store or not offer.store.address
                or None in (offer.store.latitude, offer.store.longitude)
                or not offer.id.isascii() or not offer.id.isdecimal() or ambiguous_amount(offer.name)
                or 'в ассортименте' in offer.name.casefold()
                or offer.price_basis != 'package' or offer.amount is None):
            continue
        if not (magnit_store_type(offer) if source == 'magnit' else has_exact_pickup_card(offer)):
            continue
        price_at = price_refresh_due_at(raw)
        stock = saved_online_stock(row,raw,as_of=clock) or availability_observation(raw,as_of=clock)
        check = row.get('background_check',{})
        tried = evidence_age(check.get('checked_at'),as_of=clock)
        if (tried is not None and 0 <= tried < 3600
                and (not check.get('stock_confirmed') or source == 'lenta' and not check.get('price_read'))):
            continue
        if price_at is not None and price_at <= clock.timestamp():
            due.append((0,price_at,row['key'],row))
        elif source == 'magnit' and stock['state'] == 'unknown':
            ages = [age for age in (evidence_age(stock['observed_at'],as_of=clock),tried) if age is not None]
            due.append((1,-min(ages,default=float('inf')),row['key'],row))
    return min(due)[-1] if due else None


@lru_cache(maxsize=4096)
def reviewed_keys_for_offer(raw):
    from .product_identity import product_keys
    return tuple(product_keys(json.loads(raw)))


def deal_terms(o):
    promotion = o.get('quantity_promotion')
    quantity_terms = (promotion['price_rub'], promotion['minimum_quantity'],
                      bool(promotion.get('requires_loyalty')), promotion.get('bundle_total_rub'),
                      promotion.get('valid_until')) if promotion else None
    return (o.get('price_rub'), o.get('regular_price_rub'), bool(o.get('requires_loyalty')),
            o.get('applied_min_quantity'), quantity_terms)


def matches_selected_deal(selected, offer):
    return deal_terms(selected) == deal_terms(offer)


def selected_promotion(offer):
    return bool(not offer.get('price_is_reference_only') and (
        (offer.get('regular_price_rub') or 0) > offer['price_rub']
        or offer.get('quantity_promotion') or offer.get('applied_min_quantity')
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
        for row in rows:
            o=row['current'] or row['original']
            store_id=(o.get('store') or {}).get('id')
            row['product_url']=o.get('url')
            if store_id and o['source']=='pyaterochka':
                row['product_url']=live_pyaterochka_url(o['id'],store_id)
            elif store_id and o['source']=='magnit':
                row['product_url']=live_magnit_url(o['id'],store_id,SearchRequest(query='товар'))
            current = row['current']
            row['change_rub']=round(current['price_rub']-row['original']['price_rub'],2) if current and not current.get('price_is_reference_only') else None
            row['observation']=observation(o,row['check_status'],row['checked_at'],stock=saved_online_stock(row,o))
            row['field_feedback']=feedback.for_offer(o,states)
            row['shelf_assessment']=shelf_assessment(o)
            selected = row.get('selected_offer') or row['original']
            row['recommendation_eligible']=(row['observation']['price_fresh'] and not o.get('price_is_reference_only')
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
                     background=False):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT data FROM products WHERE key=?',(key,)).fetchone()[0]
            row=json.loads(raw)
            if expected_version is not None and expected_version!=row['version']:return False
            last_attempt = max(row.get('checked_at') or '',(row.get('background_check') or {}).get('checked_at') or '')
            if stamp<last_attempt:return False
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
            observed = observation(current,status)
            if background:
                previous = row['current'] or row['original']
                stock = observed['availability_observation'] if current else {}
                stock_confirmed = (stock.get('state') in {'available','unavailable'}
                                   and stock.get('evidence') == BACKGROUND_STOCK_EVIDENCE.get(current['source'])
                                   and bool(current.get('stock_observed_at')))
                last_stock = stock if stock_confirmed else saved_online_stock(row,previous) or availability_observation(previous)
                has_price = observed['price_observation_fresh']
                if not has_price and current:
                    status = 'availability_only' if stock_confirmed else 'unconfirmed'
                row['background_check'] = {
                    'checked_at':stamp,'outcome':status,'price_read':has_price,'stock_confirmed':stock_confirmed,
                    'last_confirmed_stock':{field:last_stock.get(field) for field in ('observed_at','reported_state','evidence')},
                }
                if not has_price:
                    due_at = price_refresh_due_at(previous)
                    if due_at is not None and due_at <= datetime.fromisoformat(stamp).timestamp():
                        row.update(check_status='unconfirmed' if stock_confirmed else status,checked_at=stamp)
                    db.execute('UPDATE products SET data=? WHERE key=?',(json.dumps(row,ensure_ascii=False),key))
                    return status
            archived = False
            unavailable = status == 'unavailable' and observed['state'] == 'unavailable'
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
                fields=('price','discount','card','applied_quantity','quantity_terms')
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

    async def check(self, engine, *, preserve_choices=False, keys=None, compact=False, due_prices=False):
        selected = [row for row in self.selected() if keys is None or row['key'] in keys]
        progress=current_progress.get()
        if due_prices and 'wishlist_checkpoint' not in (progress or {}):
            row = next_due_price_check(selected, datetime.now(timezone.utc),
                                       due_price_pauses(engine.transport.runtime))
            selected = [row] if row else []
        checkpoint=(progress if progress is not None else {}).setdefault('wishlist_checkpoint',{
            'versions':{row['key']:row['version'] for row in selected},'attempted':{},'retried':{}})
        versions=checkpoint['versions']
        attempted=checkpoint['attempted']
        recovered=checkpoint['retried']
        if due_prices:
            began = checkpoint.setdefault('started_at',now())
            for row in selected:
                check = row.get('background_check') or {}
                if row['version']==versions.get(row['key']) and check.get('checked_at','')>=began:
                    attempted.setdefault(row['key'],check['outcome'])
        deadline=time.monotonic()+min(280,(progress or {}).get('deadline',time.time()+300)-time.time()-2)
        if progress is not None:
            progress['phase']='wishlist_check'
        if save:=save_progress.get():
            save()
        await self._check_rows(engine,[row for row in selected if row['version']==versions.get(row['key'])
                                       and row['key'] not in attempted],deadline,preserve_choices,attempted=attempted,
                               background=due_prices)
        recovery_rows = []
        for row in self.selected():
            status = attempted.get(row['key'])
            if row['version'] != versions.get(row['key']) or not status:
                continue
            if status in {'error','budget_exhausted','not_checked_budget'}:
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
            if status=='selection_changed' or row['version']!=versions[key] and row['disposition']=='wishlist':
                status='selection_changed'
            elif status in {'refreshed','unavailable'} and row['observation']['state'] not in {'fresh','no_discount','unavailable'}:
                status='unconfirmed'
            outcomes[key]=status
        archived=sum(value in {'archived_unavailable','archived_terms_changed'} for value in outcomes.values())
        read=archived+sum(value in {'refreshed','unavailable','availability_only'} for value in outcomes.values())
        summary={'selected_at_start':len(versions),'read':read,'unverified':len(versions)-read,
                 'archived':archived,'outcomes':outcomes}
        if due_prices:
            checks = [row.get('background_check') or {} for row in view['items']
                      if row['key'] in attempted and row['version']==versions[row['key']]]
            checks = [check for check in checks if check.get('checked_at','')>=began]
            summary['price_read'] = sum(check['price_read'] for check in checks)
            summary['availability_read'] = sum(check['stock_confirmed'] for check in checks)
        return {'status':'complete','resumed':bool((progress or {}).get('resumed')),
                'recovery':recovery,'check_summary':summary,**view}

    async def _check_rows(self, engine, selected, deadline, preserve_choices, *, mark_skipped=True,attempted=None,
                          background=False):
        groups={}
        if attempted is None:
            attempted={}
        def remember(key,status):
            attempted[key]=status
            if save:=save_progress.get():
                save()
        for r in selected:groups.setdefault(r['original']['source'],[]).append(r)
        for source,rows in groups.items():
            for offset in range(0,len(rows),20):
                chunk=rows[offset:offset+20]
                remaining=deadline-time.monotonic()
                if remaining<=3:
                    if mark_skipped:
                        for row in chunk:
                            if not background:
                                self.update_check(row['key'],None,'not_checked_budget',now(),row['version'])
                            remember(row['key'],'not_checked_budget')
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
                        options = {}
                        if background:
                            options = {'lenta_exact_only': True} if source == 'lenta' else {'magnit_independent_fields': True}
                        result=await refresh(engine,[offer for _,offer in valid],request,
                                             budget_seconds=min(remaining,110),**options)
                        items=result['items']
                    except (httpx.HTTPError,TimeoutError,ValueError,RuntimeError,OSError):
                        items=[]
                    for index,(row,_) in enumerate(valid):
                        item=items[index] if index<len(items) else {'status':'error','checked_at':now()}
                        current=item.get('current');status=item['status']
                        # Missing/error responses do not establish absence or expiry.
                        if status=='unavailable' and current is None:status='unconfirmed'
                        saved=self.update_check(row['key'],current,status,item['checked_at'],row['version'],
                                                preserve_choices=preserve_choices,background=background)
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


class WishlistRefreshScope(BaseModel):
    keys: set[str] = Field(min_length=1, max_length=50)


def install(app,engine):
    state=Wishlist(engine.transport.runtime)
    jobs=SearchJobs(lambda request:state.check(engine, preserve_choices=request.preserve_choices,
                                               keys=request.keys, compact=request.compact,due_prices=request.due_prices),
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
        result=store_map(state.view(), coverage_inventory(engine.sources()),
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
    async def start(preserve_choices: bool = False, compact:bool=False, scope: WishlistRefreshScope | None = None, attempt_key:AttemptKey=None):
        request = WishlistRefreshRequest(query='Желаемое', budget_seconds=300, max_requests=1000,
                                         preserve_choices=preserve_choices, keys=tuple(sorted(scope.keys)) if scope else None,
                                         compact=compact)
        return await jobs.start_http(request, attempt_key=attempt_key)

    @app.post('/api/wishlist/refresh-due-prices')
    async def start_due(attempt_key:AttemptKey=None):
        request = WishlistRefreshRequest(query='Желаемое',budget_seconds=45,max_requests=1,
                                         preserve_choices=True,compact=True,due_prices=True)
        try:
            if not jobs.attempt_job(request,attempt_key):
                clock = datetime.now(timezone.utc)
                paused = due_price_pauses(engine.transport.runtime)
                if next_due_price_check(state.selected(), clock, paused) is None:
                    active_pauses = {source: until for source, until in paused.items() if until > clock.timestamp()}
                    if active_pauses:
                        return {'status': 'backoff', 'retry_after': min(active_pauses.values()),
                                'paused_sources': sorted(active_pauses)}
                    return {'status': 'not_due'}
        except ValueError as error:
            raise HTTPException(409,str(error)) from error
        return await jobs.start_http(request,attempt_key=attempt_key)

    @app.get('/api/wishlist/jobs/{job_id}')
    async def poll(job_id:str):return await jobs.poll(job_id,wait_seconds=5)
    return jobs
