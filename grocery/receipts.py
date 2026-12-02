"""Reconcile fiscal receipt lines against saved recommendations."""
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal

from pydantic import BaseModel, Field, model_validator

from .discounts import checkout_prices
from .field_feedback import FieldFeedback, FieldReport
from .market import canonical_text
from .purchase_mode import purchase_channel
from .ranking import normalized_address


class ReceiptLine(BaseModel):
    name: str = Field(min_length=1, max_length=1000)
    sku: str | None = None
    gtin: str | None = None
    quantity: Decimal = Field(gt=0, max_digits=9, decimal_places=3)
    total_paid_rub: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    conditions: str = Field(default='', max_length=1000)
    loyalty_used: bool | None = None


class Receipt(BaseModel):
    fiscal_drive: str = Field(pattern=r'^\d{10,20}$')
    fiscal_document: str = Field(pattern=r'^\d{1,12}$')
    fiscal_sign: str = Field(pattern=r'^\d{1,12}$')
    source: str = Field(min_length=1, max_length=50)
    store_id: str | None = None
    address: str = Field(min_length=5, max_length=500)
    purchased_at: datetime
    lines: list[ReceiptLine] = Field(min_length=1, max_length=300)
    total_paid_rub: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    sales_channel: str | None = Field(default=None, max_length=60)

    @model_validator(mode='after')
    def validate_time_total(self):
        if self.purchased_at.tzinfo is None or self.purchased_at > datetime.now(timezone.utc)+timedelta(minutes=5):
            raise ValueError('Нужна фактическая дата покупки с часовым поясом')
        if sum(x.total_paid_rub for x in self.lines) != self.total_paid_rub:
            raise ValueError('Сумма строк не совпадает с итогом чека')
        return self


def exact_line(line, offer):
    if line.gtin and offer.get('gtin_verified') and line.gtin != offer.get('gtin'):
        return False
    if line.sku:
        return line.sku == offer['id']
    if line.gtin and offer.get('gtin_verified'):
        return line.gtin == offer.get('gtin')
    return canonical_text(line.name) == canonical_text(offer['name'])


def recommendations(data):
    for route in [*(data.get('receipt_routes') or []), data.get('route') or {}]:
        stamp=route.get('calculated_at')
        if not stamp:
            continue
        for plan in route.get('plans', [])[:1]:
            if plan.get('status')=='ok':
                yield from ({**x, 'recommended_at':stamp} for s in plan['stops'] for x in s['items'])


def _candidates(receipt, line, items):
    candidates = {}
    for item in items:
        offer = item.get('original_offer') or item.get('offer') or item.get('original')
        if not offer:
            continue
        store = offer.get('store') or {}
        channel = offer.get('sales_channel')
        if (offer['source'] != receipt.source or not offer.get('store_context_verified')
                or offer.get('price_is_reference_only') or not store.get('id')
                or receipt.store_id and str(store['id']) != receipt.store_id
                or normalized_address(store.get('address')) != normalized_address(receipt.address)):
            continue
        if receipt.sales_channel:
            if channel != receipt.sales_channel:
                continue
        elif purchase_channel(offer) in {'excluded','delivery','online_pickup'}:
            continue
        if not exact_line(line, offer):
            continue
        stamp=item.get('recommended_at') or offer.get('observed_at')
        try:
            when=datetime.fromisoformat(stamp)
            observed=datetime.fromisoformat(offer['observed_at'])
            if max(when,observed) > receipt.purchased_at:
                continue
        except (ValueError,TypeError,KeyError):
            continue
        # A generated route takes precedence over a later refresh of the same SKU.
        rank=(bool(item.get('recommended_at')),when)
        key=(offer['id'],store['id'],channel)
        if key not in candidates or rank > candidates[key][0]:
            candidates[key]=(rank,{'offer':offer,'item_id':item.get('id'),'recommended_at':stamp,
                                    'recommended_quantity':item.get('quantity')})
    return [candidate for _,candidate in candidates.values()]


def _offer_key(offer):
    return (offer['source'],offer['store']['id'],offer['id'],offer.get('sales_channel'),
            offer.get('amount'),offer.get('amount_unit'),offer.get('gtin') if offer.get('gtin_verified') else None)


def _price_checks(rows):
    groups={}
    unresolved={_offer_key(candidate['offer']) for row in rows for candidate in row.get('candidates',[])}
    for row in rows:
        if offer:=row.get('offer'):
            groups.setdefault(_offer_key(offer),[]).append(row)
    for key, group in groups.items():
        offer=group[0]['offer']
        if key in unresolved:
            for row in group:
                row['status']='related_line_pending'
            continue
        if offer.get('price_basis') not in {'package','piece'} or not all(row['quantity'].is_integer() for row in group):
            for row in group:
                row['status']='incompatible_units'
            continue
        quantity=int(sum(row['quantity'] for row in group))
        total=sum(Decimal(str(row['total_paid_rub'])) for row in group)
        quote=checkout_prices(offer,quantity)
        actual_unit=(total/quantity).quantize(Decimal('.01'))
        card={row['loyalty_used'] for row in group if row['loyalty_used'] is not None}
        expected=quote['total_rub']
        difference=float(total-Decimal(str(expected))) if expected is not None else None
        if expected is None or quote['requires_loyalty'] and card=={False,True}:
            status='terms_unconfirmed'
        elif quote['requires_loyalty'] and card=={False}:
            status='terms_not_met'
        elif difference==0:
            status='matched'
        elif quote['requires_loyalty'] and card!={True}:
            status='terms_unconfirmed'
        else:
            status='price_difference'
        for row in group:
            row.update(status=status,checked_quantity=quantity,checkout_price_rub=float(actual_unit),
                       recommended_price_rub=quote['unit_rub'],recommended_total_rub=expected,
                       difference_rub=round(float(actual_unit)-quote['unit_rub'],2) if expected is not None else None,
                       difference_total_rub=difference,
                       recommended_terms={'requires_loyalty':quote['requires_loyalty'],'quantity_offer':quote['conditional'],
                                          'quantity_offer_applies':quote['applies']})


def _payload_hash(receipt):
    payload=receipt.model_dump(mode='json')
    if payload['sales_channel'] is None:
        del payload['sales_channel']
    for line in payload['lines']:
        if line['loyalty_used'] is None:
            del line['loyalty_used']
    return hashlib.sha256(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


class Receipts:
    def __init__(self, runtime):
        self.runtime=runtime
        self.path=runtime/'receipt-checks.sqlite3'
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY,input_hash TEXT,data TEXT)')
        self.path.chmod(0o600)

    def docs(self, list_id=None):
        with closing(sqlite3.connect(self.path)) as db:
            docs=[json.loads(raw) for raw, in db.execute('SELECT data FROM receipts ORDER BY rowid DESC')]
        return [d for d in docs if list_id is None or d.get('list_id')==list_id]

    def checks(self):
        return [{'receipt_id':d['receipt_id'],'purchased_at':d['purchased_at'],'address':d['address'],**line}
                for d in self.docs() for line in d['lines']]

    def _record_checkout(self, result):
        feedback=FieldFeedback(self.runtime)
        seen=set()
        for row in result['lines']:
            price=row.get('checkout_price_rub',row['unit_paid_rub'])
            if row['status'] not in {'matched','price_difference'} or price<=0:
                continue
            key=_offer_key(row['offer'])
            if 'checkout_price_rub' in row and key in seen:
                continue
            seen.add(key)
            feedback.record(row['offer'],FieldReport(
                event_id=f"receipt-{result['receipt_id']}-{row['line']}",
                kind='checkout_match' if row['status']=='matched' else 'checkout_mismatch',
                paid_price_rub=price,occurred_at=result['purchased_at'],
                note='Сверка фискального чека. Условия: '+row['conditions']),independent=True)

    def reconcile(self, receipt, items, *, list_id=None):
        rid=hashlib.sha256('|'.join([receipt.fiscal_drive,receipt.fiscal_document,receipt.fiscal_sign]).encode()).hexdigest()
        digest=_payload_hash(receipt)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT input_hash,data FROM receipts WHERE id=?',(rid,)).fetchone()
            if old:
                if old[0]!=digest:
                    raise ValueError('Этот чек уже сохранён с другими данными. Требуется сверка')
                result=json.loads(old[1])
                if result.get('list_id') not in (None,list_id):
                    raise ValueError('Этот чек уже привязан к другому списку')
                if list_id and not result.get('list_id'):
                    result['list_id']=list_id
                    db.execute('UPDATE receipts SET data=? WHERE id=?',(json.dumps(result,ensure_ascii=False),rid))
            else:
                rows=[]
                for i,line in enumerate(receipt.lines):
                    candidates=_candidates(receipt,line,items)
                    identifier=bool(line.sku or line.gtin and candidates and candidates[0]['offer'].get('gtin_verified'))
                    unit=(line.total_paid_rub/line.quantity).quantize(Decimal('.01'))
                    row={'line':i,'name':line.name,'quantity':float(line.quantity),'total_paid_rub':float(line.total_paid_rub),
                         'unit_paid_rub':float(unit),'conditions':line.conditions,'loyalty_used':line.loyalty_used,
                         'status':'ambiguous' if len(candidates)>1 else 'needs_confirmation' if candidates else 'not_matched',
                         'candidate_count':len(candidates)}
                    if len(candidates)==1 and identifier:
                        row.update(candidates[0])
                    elif candidates:
                        row['candidates']=candidates
                    rows.append(row)
                _price_checks(rows)
                result={'receipt_id':rid,'list_id':list_id,'purchased_at':receipt.purchased_at.isoformat(),
                        'source':receipt.source,'address':receipt.address,'lines':rows,'prime_write_performed':False}
                db.execute('INSERT INTO receipts VALUES(?,?,?)',(rid,digest,json.dumps(result,ensure_ascii=False)))
        # Retrying the same import also completes any checkout events left by an interrupted write.
        self._record_checkout(result)
        return result

    def resolve(self, list_id, rid, line_number, candidate_number):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            saved=db.execute('SELECT data FROM receipts WHERE id=?',(rid,)).fetchone()
            if not saved:
                raise ValueError('Чек не найден')
            result=json.loads(saved[0])
            if result.get('list_id')!=list_id or not 0<=line_number<len(result['lines']):
                raise ValueError('Строка не найдена в этом списке')
            row=result['lines'][line_number]
            chosen=row.get('chosen_candidate')
            if chosen is None:
                choices=row.get('candidates',[])
                if not 0<=candidate_number<len(choices):
                    raise ValueError('Нет такого совпадения')
                row.update(choices[candidate_number])
                row['chosen_candidate']=candidate_number
                row.pop('candidates',None)
                _price_checks(result['lines'])
                db.execute('UPDATE receipts SET data=? WHERE id=?',(json.dumps(result,ensure_ascii=False),rid))
            elif chosen!=candidate_number:
                raise ValueError('Строка уже сопоставлена с другой рекомендацией')
        self._record_checkout(result)
        return result
