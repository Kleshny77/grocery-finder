"""Shopper observations are independent of retailer stock and never reset by a fetch."""
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from typing import Literal
from pydantic import BaseModel, Field, model_validator
from .models import now
from datetime import datetime,timezone,timedelta


class FieldReport(BaseModel):
    event_id: str = Field(min_length=8, max_length=100)
    kind: Literal['not_found', 'shelf_price_question', 'found', 'checkout_match', 'checkout_mismatch', 'withdrawn']
    note: str = Field(default='', max_length=2000)
    paid_price_rub: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    expected_version: int = Field(default=0, ge=0)
    occurred_at: datetime | None = None

    @model_validator(mode='after')
    def receipt_price(self):
        if self.occurred_at and (self.occurred_at.tzinfo is None or self.occurred_at>datetime.now(timezone.utc)+timedelta(minutes=5)):
            raise ValueError('Нужны время события с часовым поясом и дата не в будущем')
        if self.kind == 'checkout_mismatch' and self.paid_price_rub is None:
            raise ValueError('Для расхождения на кассе нужна фактическая цена')
        return self


def identity(offer):
    o=offer.model_dump() if hasattr(offer,'model_dump') else offer
    store=o.get('store') or {}
    if not store.get('id') or not o.get('store_context_verified'):
        raise ValueError('Нужен конкретный подтверждённый магазин')
    return [o['source'],o.get('sales_channel'),str(store['id']),str(o['id'])]


def key(offer):
    return hashlib.sha256(json.dumps(identity(offer),ensure_ascii=False).encode()).hexdigest()


def recent_visit(report, as_of):
    if not report:
        return False
    observed = datetime.fromisoformat(report.get('occurred_at') or report['reported_at'])
    return timedelta(0) <= as_of - observed <= timedelta(days=1)


def route_store_issues(states, as_of):
    """Multiple recent discrepancies at one branch affect detours, not its catalog."""
    discrepancies = Counter()
    for state in states.values():
        for report in (state.get('stock_issue'), state.get('price_issue')):
            if recent_visit(report, as_of):
                discrepancies[tuple(report['identity'][:3])] += 1
                break
    return {store for store, count in discrepancies.items() if count >= 3}


def route_item_issue(offer, field, affected_stores, as_of):
    if field and field['blocks_recommendation']:
        return 'shopper_report_unresolved'
    try:
        store = tuple(identity(offer)[:3])
    except ValueError:
        return None
    if store not in affected_stores:
        return None
    found = (field or {}).get('last_report')
    if recent_visit(found, as_of) and found['kind'] in {'found', 'checkout_match'}:
        return None
    return 'store_shelf_discrepancies'


class FieldFeedback:
    def __init__(self,runtime):
        self.path=runtime/'field-feedback.sqlite3'
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,event_id TEXT UNIQUE,offer_key TEXT,data TEXT)')
            db.execute('CREATE INDEX IF NOT EXISTS field_offer ON events(offer_key,seq)')
        self.path.chmod(0o600)

    def record(self,offer,report,*,independent=False):
        k=key(offer)
        o=offer.model_dump() if hasattr(offer,'model_dump') else offer
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            existing=db.execute('SELECT offer_key,data FROM events WHERE event_id=?',(report.event_id,)).fetchone()
            if existing:
                old=json.loads(existing[1])
                if existing[0]!=k or any(old.get(f)!=getattr(report,f) for f in ('kind','note','paid_price_rub')) or report.occurred_at and old.get('occurred_at')!=report.occurred_at.isoformat():
                    raise ValueError('Идентификатор уже использован для другой отметки')
            else:
                version=db.execute('SELECT COALESCE(MAX(seq),0) FROM events WHERE offer_key=?',(k,)).fetchone()[0]
                if not independent and report.expected_version!=version:
                    raise ValueError('Отметка уже изменилась. Обновите список перед исправлением')
                d={**report.model_dump(mode='json'),'occurred_at':report.occurred_at.isoformat() if report.occurred_at else now(),'identity':identity(o),'name':o['name'],'address':o['store'].get('address'),
                   'reported_at':now(),'catalog_price_rub':o['price_rub'],'catalog_observed_at':o.get('observed_at')}
                db.execute('INSERT INTO events(event_id,offer_key,data) VALUES(?,?,?)',(report.event_id,k,json.dumps(d,ensure_ascii=False)))
        return self.for_offer(o)

    def states(self):
        out={}
        with closing(sqlite3.connect(self.path)) as db:
            events=[(seq,k,json.loads(data)) for seq,k,data in db.execute('SELECT seq,offer_key,data FROM events')]
            events.sort(key=lambda x:(datetime.fromisoformat(x[2].get('occurred_at') or x[2]['reported_at']),x[0]))
            for seq,k,d in events:
                r=out.setdefault(k,{'version':0,'stock_issue':None,'price_issue':None,'last_report':None})
                r.update(version=max(seq,r['version']),last_report=d)
                if d['kind']=='not_found':r['stock_issue']=d
                elif d['kind'] in {'found','checkout_match','checkout_mismatch','withdrawn'}:r['stock_issue']=None
                if d['kind'] in {'shelf_price_question','checkout_mismatch'}:r['price_issue']=d
                elif d['kind'] in {'checkout_match','withdrawn'}:r['price_issue']=None
        for r in out.values():
            r['blocks_recommendation']=bool(r['stock_issue'] or r['price_issue'])
            labels=[]
            if r['stock_issue']:labels.append('Не найден на полке при твоём визите; это не подтверждение нулевого остатка')
            if r['price_issue']:
                labels.append('Цена на кассе расходится с каталогом' if r['price_issue']['kind']=='checkout_mismatch'
                              else 'Есть сомнение по ценнику; цена на кассе пока не проверена')
            r['label']='. '.join(labels) or 'Замечание снято после твоей проверки'
            r['resolution']='Повторное чтение сайта не снимает замечание. Нужна новая проверка на месте или исправление твоей отметки.'
        return out

    def for_offer(self,offer,states=None):
        try:k=key(offer)
        except ValueError:return None
        return (self.states() if states is None else states).get(k)

    def evidence_counts(self):
        counts = {}
        labels = {'found':'shelf_found', 'not_found':'shelf_not_found',
                  'shelf_price_question':'shelf_price_disputed',
                  'checkout_match':'checkout_price_agreed', 'checkout_mismatch':'checkout_price_disagreed'}
        with closing(sqlite3.connect(self.path)) as db:
            for raw, in db.execute('SELECT data FROM events'):
                event = json.loads(raw)
                if label := labels.get(event['kind']):
                    source = event['identity'][0]
                    counts.setdefault(source,Counter())[label] += 1
        return {source:dict(values) for source,values in counts.items()}

    def decorate(self,offers):
        states=self.states()
        for o in offers:
            r=self.for_offer(o,states)
            if r:o.metrics['field_feedback']=r
            else:o.metrics.pop('field_feedback',None)


def shelf_assessment(offer):
    o=offer.model_dump() if hasattr(offer,'model_dump') else offer
    stock=o.get('stock')
    low=isinstance(stock,(int,float)) and 0<stock<=3 and o.get('price_basis') in {'package','piece'}
    return {'physical_stock_verified':False,'catalog_quantity':stock,'low_catalog_quantity':low,
            'label':('По данным каталога осталось мало: '+str(stock).removesuffix('.0')+' шт. Не стоит идти только ради этого товара.' if low
                     else 'Остаток из каталога; наличие на полке не проверено' if stock is not None
                     else 'Количество неизвестно; наличие на полке не проверено')}
