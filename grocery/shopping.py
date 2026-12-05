"""Local selected purchases, pack arithmetic and bounded basket comparison."""
import json
import math
import sqlite3
import uuid
from contextlib import closing
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from itertools import combinations, permutations
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ConfigDict
from .models import Offer, SearchRequest, now
from .market import identity, canonical_brand, canonical_text, fresh, price_row
from .product_identity import listing_sku
from .ranking import rank, access_group, relevance
from .preferences import sales_scope_allowed
from .discounts import checkout_prices
from .normalize import finalize_offer
from .walking import FOOT_ROUTER
from .zones import location_for
from .offer_state import catalog_order_unavailable, observation
from .purchase_mode import PurchaseMode,purchase_mode_issue


class SelectionConflict(ValueError):
    pass


class Reference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: str
    offer_id: str
    store_id: str | None = None
    sales_channel: str | None = None


class Selection(Reference):
    quantity: int = Field(default=1, ge=1, le=100)


class SaveList(BaseModel):
    search_id: str
    name: str = Field(default='Покупки', min_length=1, max_length=100)
    items: list[Selection] = Field(min_length=1, max_length=50)


class Need(BaseModel):
    reference: Reference
    amount: float = Field(gt=0, le=100000)
    unit: Literal['g','ml','piece','package']
    fixed_store: bool = False


class BasketRequest(BaseModel):
    needs: list[Need] = Field(min_length=1, max_length=12)
    max_stores: int = Field(default=3, ge=1, le=3)
    max_distance_m: int = Field(default=6000, ge=200, le=30000)
    max_spend_rub: float | None = Field(default=None, gt=0)
    start_zone: Literal['home','pokra'] = 'home'
    return_home: bool = True
    purchase_mode: PurchaseMode = 'store_or_pickup'


class TasteRequest(BaseModel):
    search_id: str
    reference: Reference
    verdict: Literal['like','avoid']
    scope: Literal['product','brand'] = 'product'
    purpose: Literal['self','gifts','all'] = 'self'
    note: str = Field(default='', max_length=300)


def reference_key(o):
    return (o.source,o.id,o.store.id if o.store else None,o.sales_channel)


def allowed(o):
    return sales_scope_allowed(o.source, o.sales_channel)


def resolve(snapshot, reference):
    rows = [o for r in snapshot.results for o in r.offers if allowed(o) and o.source==reference.source
        and o.id==reference.offer_id and (reference.store_id is None or o.store and o.store.id==reference.store_id)
        and (reference.sales_channel is None or o.sales_channel==reference.sales_channel)]
    unique = {reference_key(o):o for o in rows}
    if len(unique)!=1: raise ValueError('Товар не найден или неоднозначен. Укажите филиал и канал цены.')
    return next(iter(unique.values())).model_copy(deep=True)


def eligible(snapshot, *, walking=False):
    raw=[o.model_copy(deep=True) for r in snapshot.results for o in r.offers if allowed(o) and fresh(o,300)]
    ranked=rank(raw,snapshot.request)
    keys=['nearby_catalog','nearby_confirmed']
    if not walking:keys+=['address_catalog','delivery_confirmed']
    return [o for key in keys for o in ranked['groups'][key]]


def raw_eligible(snapshot, *, walking=False):
    result=[]
    scopes={'nearby_catalog','nearby_confirmed'} | (set() if walking else {'address_catalog','delivery_confirmed'})
    # Per-offer validation avoids display deduplication losing other branches.
    for r in snapshot.results:
        if r.status not in {'ok','partial'} or r.read_method=='access_check':continue
        for o in r.offers:
            if not allowed(o) or not fresh(o,300):continue
            checked=rank([o.model_copy(deep=True)],snapshot.request.model_copy(update={'quantity':1}))
            if checked['matched_offers'] and access_group(o,snapshot.request) in scopes:result.append(o.model_copy(deep=True))
    return result


class ShoppingState:
    def __init__(self,runtime):
        self.path=runtime/'shopping.sqlite3'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS lists(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS tastes(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS list_history(id INTEGER PRIMARY KEY,list_id TEXT,data TEXT,after_version INTEGER,changed_at TEXT)')
        self.path.chmod(0o600)

    def write(self,table,key,value,*,preserve_choices=True):
        if table not in {'lists','tastes'}:raise ValueError('Неверная коллекция')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            count=db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
            exists=db.execute(f'SELECT 1 FROM {table} WHERE id=?',(key,)).fetchone()
            if count >= (30 if table=='lists' else 200) and not exists:raise ValueError('Достигнут лимит сохранённых записей. Удалите ненужные.')
            if table=='lists' and exists:
                previous=json.loads(db.execute('SELECT data FROM lists WHERE id=?',(key,)).fetchone()[0])
                if preserve_choices:
                    by_key={reference_key(Offer.model_validate(x['offer'])):x for x in previous['items']}
                    removed=previous.get('removed_items',[])
                    removed_keys={reference_key(Offer.model_validate(x['offer'])) for x in removed}
                    value['items']=[x for x in value['items'] if reference_key(Offer.model_validate(x['offer'])) not in removed_keys]
                    for row in value['items']:
                        prior=by_key.get(reference_key(Offer.model_validate(row['offer'])))
                        if prior:
                            for field in ('id','selected','purchased','quantity','version','original_offer','defer_reason','priority'):
                                if field in prior:row[field]=prior[field]
                    incoming={reference_key(Offer.model_validate(x['offer'])) for x in value['items']}
                    value['items'].extend(x for k,x in by_key.items() if k not in incoming)
                    value['removed_items']=removed
                    if len(value['items'])>50:raise ValueError('Повторная сборка превысила 50 позиций. Существующий выбор сохранён; создайте отдельный список.')
                    value['route_stale']=True
                value['version']=previous.get('version',0)+1
                db.execute('INSERT INTO list_history(list_id,data,after_version,changed_at) VALUES(?,?,?,?)',(key,json.dumps(previous,ensure_ascii=False),value['version'],now()))
            elif table=='lists':value.setdefault('version',0)
            db.execute(f'INSERT OR REPLACE INTO {table} VALUES (?,?)',(key,json.dumps(value,ensure_ascii=False)))
        return value

    def mutate_list(self,key,change):
        """All edits use the latest row in one write transaction, including async refreshes."""
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            found=db.execute('SELECT data FROM lists WHERE id=?',(key,)).fetchone()
            if not found:raise ValueError('Запись не найдена')
            data=json.loads(found[0]);change(data)
            data['version']=data.get('version',0)+1;data['updated_at']=now()
            db.execute('INSERT INTO list_history(list_id,data,after_version,changed_at) VALUES(?,?,?,?)',(key,found[0],data['version'],now()))
            db.execute('UPDATE lists SET data=? WHERE id=?',(json.dumps(data,ensure_ascii=False),key))
        return data

    def edit_list(self,key,request):
        def change(data):
            known={x['id'] for x in data['items']}
            priorities=getattr(request,'priorities',{})
            if any(isinstance(v,bool) or v not in (1,2,3) for v in priorities.values()):raise ValueError('Приоритет должен быть 1, 2 или 3')
            touched=set(priorities)|set(request.quantities)|set(request.remove_item_ids)|set(request.selected)|set(request.purchased)
            if not touched.issubset(known):raise ValueError('Нет такой позиции в списке')
            if any(isinstance(v,bool) or not 1<=v<=100 for v in request.quantities.values()):raise ValueError('Количество должно быть от 1 до 100')
            for x in data['items']:
                if x['id'] not in touched:continue
                expected=request.versions.get(x['id'])
                if expected is None and x.get('version',0)>0:raise SelectionConflict('Обновите страницу: эта вкладка использует старый способ сохранения отметок. Выбор на Mac сохранён.')
                if expected is not None and expected!=x.get('version',0):raise SelectionConflict('Отметка изменена в другой вкладке. Новая версия сохранена; ваш выбор можно повторить после обновления.')
                x['version']=x.get('version',0)+1
                x['priority']=priorities.get(x['id'],x.get('priority',2))
                x['quantity']=request.quantities.get(x['id'],x['quantity'])
                x['selected']=request.selected.get(x['id'],x.get('selected',True))
                x['purchased']=request.purchased.get(x['id'],x.get('purchased',False))
                x['defer_reason']='not_today' if not x['selected'] else None
            data.setdefault('removed_items',[]).extend(x for x in data['items'] if x['id'] in request.remove_item_ids)
            data['items']=[x for x in data['items'] if x['id'] not in request.remove_item_ids]
            if request.name:data['name']=request.name
            data['route_stale']=True
        self.mutate_list(key,change)
        return self.list_view(key)

    def undo_list(self,key,version):
        def change(data):
            if data.get('version',0)!=version:raise SelectionConflict('Список уже изменён; отмена этой версии недоступна')
            with closing(sqlite3.connect(self.path)) as db:
                row=db.execute('SELECT data FROM list_history WHERE list_id=? AND after_version=? ORDER BY id DESC LIMIT 1',(key,version)).fetchone()
            if not row:raise ValueError('Нет изменения для отмены')
            old=json.loads(row[0]);current={x['id']:x for x in data['items']}
            for x in old['items']:
                latest=current.get(x['id'])
                if latest:
                    for field in ('offer','refresh_status','last_refresh_at'):
                        if field in latest:x[field]=latest[field]
                x['version']=max(x.get('version',0), (latest or {}).get('version',0))+1
            data['items']=old['items'];data['removed_items']=old.get('removed_items',[]);data['name']=old['name'];data['route_stale']=True
        self.mutate_list(key,change)
        return self.list_view(key)

    def read(self,table,key=None):
        if table not in {'lists','tastes'}:raise ValueError('Неверная коллекция')
        with closing(sqlite3.connect(self.path)) as db:
            if key is None:return [json.loads(r[0]) for r in db.execute(f'SELECT data FROM {table} ORDER BY rowid DESC')]
            row=db.execute(f'SELECT data FROM {table} WHERE id=?',(key,)).fetchone()
        if row is None:raise ValueError('Запись не найдена')
        return json.loads(row[0])

    def delete(self,table,key):
        if table not in {'lists','tastes'}:raise ValueError('Неверная коллекция')
        with closing(sqlite3.connect(self.path)) as db, db:
            changed=db.execute(f'DELETE FROM {table} WHERE id=?',(key,)).rowcount
        return {'deleted':bool(changed),'id':key}

    def save_list(self,engine,request,list_id=None):
        snapshot=engine._get_snapshot(request.search_id)
        if list_id:self.read('lists',list_id)
        entries=[];seen=set()
        for ref in request.items:
            o=resolve(snapshot,ref);key=reference_key(o)
            if key in seen:raise ValueError('Повтор товара в том же магазине; измените количество.')
            seen.add(key)
            entries.append({'id':uuid.uuid4().hex,'offer':o.model_dump(),'original_offer':o.model_dump(),'quantity':ref.quantity,'refresh_status':'not_requested','version':0,'selected':True,'purchased':False})
        list_id=list_id or uuid.uuid4().hex
        return self.write('lists',list_id,{'id':list_id, 'name':request.name,
            'request':snapshot.request.model_dump(),'items':entries,'saved_at':now()})

    def list_view(self,key):
        from datetime import datetime, timezone
        from .field_feedback import FieldFeedback,route_item_issue,route_store_issues,shelf_assessment
        feedback=FieldFeedback(self.path.parent);states=feedback.states()
        as_of=datetime.now(timezone.utc)
        affected=route_store_issues(states,as_of)
        data=self.read('lists',key)
        data['field_evidence_counts']=feedback.evidence_counts()
        data.setdefault('version',0)
        for item in data['items']:
            o=Offer.model_validate(item['offer'])
            item.setdefault('version',0)
            item['observation']=observation(item['offer'],item.get('refresh_status','not_checked'),item.get('last_refresh_at'))
            item['price_fresh']=allowed(o) and item['observation']['price_fresh']
            item['needs_refresh']=not item['price_fresh']
            item['field_feedback']=feedback.for_offer(o,states)
            item['shelf_assessment']=shelf_assessment(o)
            item['route_issue']=route_item_issue(o,item['field_feedback'],affected,as_of)
            item['recommendation_eligible']=(item['price_fresh']
                and not catalog_order_unavailable(item['observation'].get('catalog_availability'))
                and not (item['field_feedback'] or {}).get('blocks_recommendation'))
        blocked={x['id'] for x in data['items'] if x['route_issue']}
        route_ids={x['id'] for p in (data.get('route') or {}).get('plans',[]) for s in p.get('stops',[]) for x in s.get('items',[])}
        data['route_blocked_by_feedback']=bool(blocked & route_ids)
        if data['route_blocked_by_feedback']:data['route_stale']=True
        data['note']='Сохранённые наблюдения, не обещание текущей цены или остатка. Для прогулки обновите выбранные позиции.'
        return data

    def save_taste(self,engine,req):
        o=resolve(engine._get_snapshot(req.search_id),req.reference)
        match=canonical_brand(o) if req.scope=='brand' else identity(o)
        if not match:raise ValueError('Недостаточно данных для однозначного товара или марки.')
        encoded=json.dumps(match,ensure_ascii=False,sort_keys=True)
        import hashlib
        key=hashlib.sha256((req.scope+'|'+req.purpose+'|'+encoded).encode()).hexdigest()[:32]
        return self.write('tastes',key,{'id':key,'scope':req.scope,'purpose':req.purpose,'match':encoded,
            'verdict':req.verdict,'note':req.note,'label':canonical_brand(o) if req.scope=='brand' else o.name,'saved_at':now()})

    def preference(self,o,purpose,rows=None):
        found=[]
        for r in self.read('tastes') if rows is None else rows:
            if r['purpose'] not in {'all','gifts' if purpose=='gifts' else 'self'}:continue
            match=canonical_brand(o) if r['scope']=='brand' else identity(o)
            if match and json.dumps(match,ensure_ascii=False,sort_keys=True)==r['match']:found.append(r)
        if not found:return None
        # An exact-product decision overrides a brand preference.
        found.sort(key=lambda r:r['scope']!='product')
        return found[0]


def equal_volume_unit(total, amount, unit):
    divisor = {'g':('kg', 1000), 'ml':('liter', 1000), 'piece':('piece', 1)}.get(unit)
    if not divisor or not amount:
        return None, None
    kind, scale = divisor
    price = (Decimal(str(total)) * scale / Decimal(str(amount))).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP)
    return float(price), kind


def package_cost(o, need, request):
    if not allowed(o) or o.price_is_reference_only:
        return None
    finalize_offer(o)
    weight_unit = {'kg':'g', 'liter':'ml'}.get(o.price_basis)
    if weight_unit:
        # A published price threshold does not establish an orderable weight.
        if o.weight_promotion:
            return None
        quote = checkout_prices(o.model_dump(), 1, allow_loyalty=request.allow_loyalty)
        if need.unit != weight_unit or quote['unit_rub'] is None:
            return None
        requested = Decimal(str(need.amount))
        purchased = requested
        if o.source == "globus":
            weight = o.metrics.get("weight_price")
            if not isinstance(weight, dict):
                return None
            minimum, step = weight.get("minimum_order_g"), weight.get("order_step_g")
            if not (type(minimum) is int and minimum > 0 and type(step) is int and step > 0):
                return None
            extra = max(requested - minimum, Decimal(0))
            increments = (extra / step).to_integral_value(rounding=ROUND_CEILING)
            purchased = minimum + increments * step
        total = Decimal(str(quote['unit_rub'])) * purchased / 1000
        return {'offer':price_row(o),'packages':None,'price_per_package_rub':None,
                'total_rub':float(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
                'comparable_unit_price_rub':quote['unit_rub'],'comparison_unit':o.price_basis,
                'purchased_amount':float(purchased),'extra_amount':float(purchased - requested),'requested_amount':need.amount,
                'unit':need.unit,'promotion_condition':o.price_condition,
                'requires_loyalty':quote['requires_loyalty'],'stock_guaranteed':False}
    pack_unit = 'piece' if o.price_basis == 'piece' else o.amount_unit
    pack_amount = 1 if o.price_basis == 'piece' else o.amount
    if need.unit == 'package':
        size = 1
    elif need.unit == pack_unit and pack_amount:
        size = pack_amount
    else:
        return None
    count = int((Decimal(str(need.amount)) / Decimal(str(size))).to_integral_value(rounding=ROUND_CEILING))
    if not 1 <= count <= 100:
        return None
    offer = o.model_dump()
    quote = checkout_prices(offer, count, allow_loyalty=request.allow_loyalty)
    condition = quote['conditional']
    if condition and count < condition['minimum'] <= 100:
        bundle = checkout_prices(offer, condition['minimum'], allow_loyalty=request.allow_loyalty)
        if bundle['applies'] and bundle['total_rub'] is not None and (
                quote['total_rub'] is None or bundle['total_rub'] < quote['total_rub']):
            count, quote = condition['minimum'], bundle
    if quote['total_rub'] is None:
        return None
    if quote['applies'] and condition:
        terms = condition['condition'] or f'Условие количества · {condition["minimum"]} шт.'
    else:
        terms = o.price_condition
    unit_price, unit = equal_volume_unit(quote['total_rub'], pack_amount * count if pack_amount else None, pack_unit)
    return {'offer':price_row(o),'packages':count,'price_per_package_rub':quote['unit_rub'],
            'total_rub':quote['total_rub'],'purchased_amount':round(size*count,6),
            'extra_amount':round(size*count-need.amount,6),'requested_amount':need.amount,'unit':need.unit,
            'comparable_unit_price_rub':unit_price,'comparison_unit':unit,
            'requires_loyalty':quote['requires_loyalty'],
            'single_package_price_rub':quote['single_unit_rub'],
            'promotion_condition':terms,
            'stock_guaranteed':False}


def quantity_match(original, other, unit):
    if (original.amount, original.amount_unit) == (other.amount, other.amount_unit):
        if original.package_revision and other.package_revision and original.package_revision != other.package_revision:
            return None
        if original.gtin_verified and other.gtin_verified and original.gtin != other.gtin:
            return None
    if listing_sku(original) == listing_sku(other):
        return 'same_retailer_sku'
    exact = identity(original)
    if exact and exact == identity(other):
        return exact[0]
    family = identity(original, ignore_size=True) if unit != 'package' else None
    return 'same_named_variant' if family and family == identity(other, ignore_size=True) else None


def options(engine, snapshot, need, *, walking=False):
    original = finalize_offer(resolve(snapshot, need.reference))
    output = []
    tastes = engine.shopping.read('tastes')
    for candidate in raw_eligible(snapshot, walking=walking):
        taste = engine.shopping.preference(candidate, snapshot.request.purpose, tastes)
        if taste and taste['verdict'] == 'avoid':
            continue
        if need.fixed_store and (not candidate.store or not original.store
                or (candidate.source, candidate.store.id) != (original.source, original.store.id)):
            continue
        candidate = finalize_offer(candidate)
        if not (basis := quantity_match(original, candidate, need.unit)):
            continue
        if row := package_cost(candidate, need, snapshot.request):
            output.append(row | {'match_basis':basis})
    return sorted(output, key=lambda row: (row['total_rub'], row['extra_amount']))


def quantity_comparison(engine, search_id, need):
    snapshot = engine._get_snapshot(search_id)
    found = options(engine, snapshot, need)
    return {'options':found[:100], 'option_count':len(found), 'requested_amount':need.amount,
            'unit':need.unit, 'status':'ok' if found else 'no_comparable_pack',
            'note':'Сравниваем найденные фасовки того же товара по полной сумме покупки. Доставка и остаток не гарантированы.'}


async def optimize(engine,search_id,req,client=None):
    snapshot=engine._get_snapshot(search_id)
    originals=[resolve(snapshot,n.reference) for n in req.needs]
    keys=[identity(o,ignore_size=True) or reference_key(o) for o in originals]
    if len(set(keys))!=len(keys):raise ValueError('Повторяющиеся товары объедините в одну потребность.')
    from datetime import datetime, timezone
    from .field_feedback import FieldFeedback,route_item_issue,route_store_issues
    from .store_hours import route_access
    feedback=FieldFeedback(engine.transport.runtime);states=feedback.states()
    as_of=datetime.now(timezone.utc);affected=route_store_issues(states,as_of)
    choices=[[row for row in options(engine,snapshot,n,walking=True)
              if not purchase_mode_issue(row['offer'],req.purchase_mode)
              and route_access(row['offer']['source'],row['offer'].get('store') or {})['status']!='restricted'
              and not route_item_issue(row['offer'],feedback.for_offer(row['offer'],states),affected,as_of)]
             for n in req.needs]
    missing=[i for i,c in enumerate(choices) if not c]
    if missing:return {'status':'incomplete','missing_needs':missing,'plans':[]}
    store_rows={};required=set()
    for index,rows in enumerate(choices):
        for row in rows:
            o=row['offer'];s=o.get('store') or {}
            if s.get('latitude') is None or s.get('longitude') is None:continue
            key=(o['source'],s['id'])
            if key not in store_rows or o['sales_channel']=='direct':store_rows[key]=s
            if req.needs[index].fixed_store:required.add(key)
    # First include the best candidate of every need and all pinned stores.
    priority=list(required)
    for rows in choices:
        for row in rows:
            o=row['offer'];k=(o['source'],o['store']['id'])
            if k in store_rows and k not in priority:priority.append(k);break
    for key in sorted(store_rows,key=lambda k:store_rows[k].get('distance_m') or 0):
        if key not in priority:priority.append(key)
    selected=priority[:12]
    if not required.issubset(selected):return {'status':'incomplete','plans':[],'message':'Закреплённые магазины не помещаются в ограничение поиска.'}
    origin=location_for(req.start_zone);nodes=[{'latitude':origin.latitude,'longitude':origin.longitude}]+[store_rows[k] for k in selected]
    coords=';'.join(f"{n['longitude']},{n['latitude']}" for n in nodes)
    owned=client is None;client=client or httpx.AsyncClient(timeout=20)
    try:
        response=await client.get(FOOT_ROUTER+'/table/v1/foot/'+coords,params={'annotations':'distance'});response.raise_for_status()
        data=response.json();matrix=data.get('distances')
        if data.get('code')!='Ok' or not isinstance(matrix,list) or len(matrix)!=len(nodes):raise ValueError('No walking table')
        plans={};examined=0
        for count in range(1,req.max_stores+1):
            for subset in combinations(selected,count):
                if not required.issubset(subset):continue
                purchases=[]
                for rows in choices:
                    possible=[r for r in rows if (r['offer']['source'],r['offer']['store']['id']) in subset]
                    if not possible:break
                    purchases.append(min(possible,key=lambda r:r['total_rub']))
                if len(purchases)!=len(choices):continue
                used={(r['offer']['source'],r['offer']['store']['id']) for r in purchases}
                if not required.issubset(used):continue
                total=round(sum(r['total_rub'] for r in purchases),2)
                if req.max_spend_rub is not None and total>req.max_spend_rub:continue
                ids=[selected.index(k)+1 for k in sorted(used)];best=None
                for order in permutations(ids):
                    path=(0,)+order+((0,) if req.return_home else ())
                    distances=[matrix[a][b] for a,b in zip(path,path[1:])]
                    if any(not isinstance(v,(int,float)) or not math.isfinite(v) or v<0 for v in distances):continue
                    metres=sum(distances)
                    if metres<=req.max_distance_m and (best is None or metres<best[0]):best=(metres,path)
                examined+=1
                if best is None:continue
                metres,path=best
                candidate={'total_rub':total,'store_count':len(used),'distance_m':metres,'distance_kind':'walking_matrix',
                    'purchases':purchases,'stops':[{'source':selected[i-1][0],'store':nodes[i],'sales_channels':sorted({r['offer']['sales_channel'] for r in purchases if (r['offer']['source'],r['offer']['store']['id'])==selected[i-1]})} for i in path if i],
                    'map_url':'https://yandex.ru/maps/?mode=routes&rtt=pd&rtext='+'~'.join(f"{nodes[i]['latitude']},{nodes[i]['longitude']}" for i in path)}
                if len(used) not in plans or (total,metres)<(plans[len(used)]['total_rub'],plans[len(used)]['distance_m']):plans[len(used)]=candidate
        values=sorted(plans.values(),key=lambda r:(r['total_rub'],r['distance_m']))
        single=plans.get(1)
        for value in values:value['saving_vs_one_store_rub']=round(single['total_rub']-value['total_rub'],2) if single else None
        return {'status':'ok' if values else 'no_plan_within_limits','plans':values,'candidate_store_count':len(store_rows),
            'examined_store_count':len(selected),'examined_combinations':examined,'search_truncated':len(store_rows)>len(selected),
            'note':'Сравнение найденных предложений, максимум 12 кандидатов-магазинов и 3 остановки. Все потребности обязательны. Пешеходная длина из дорожной матрицы; наличие к приходу неизвестно.'}
    except (httpx.HTTPError,ValueError,TypeError,IndexError):return {'status':'routing_unavailable','plans':[],'message':'Не получены пешеходные расстояния. Прямые расстояния не подставлены.'}
    finally:
        if owned:await client.aclose()
