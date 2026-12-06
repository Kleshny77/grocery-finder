"""One saved list for table, walking stops, product information and portable export."""
import asyncio
import base64
import hashlib
import html
import json
import math
import sys
import time
from datetime import datetime
from itertools import combinations,permutations
from pathlib import Path
from typing import Literal
import httpx
from fastapi import APIRouter,HTTPException,Query
from fastapi.responses import HTMLResponse,JSONResponse,Response
from pydantic import BaseModel,Field
from .models import Offer,SearchRequest,SourceResult,now
from .shopping import allowed
from .market import attach_market
from .product_identity import same_product
from .selected_refresh import context_equal
from .product_links import live_magnit_url,live_pyaterochka_url
from .zones import location_for
from .walking import FOOT_ROUTER
from .deal_watch import Ledger
from .offer_state import observation
from .receipts import Receipt,Receipts,recommendations
from .field_feedback import FieldFeedback,FieldReport,shelf_assessment
from .purchase_mode import PurchaseMode,purchase_channel
from .route_validation import REASONS,item_issue,route_current,verify_magnit
from .shopping import SelectionConflict
from .discounts import checkout_prices, legacy_globus_weight_price
from .normalize import assorted_product


def resolve_saved_offers(engine, values):
    from .catalog_labels import apply_product_labels, supports_product_fields
    offers = [Offer.model_validate(value) for value in values]
    if any(supports_product_fields(offer.source, offer.sales_channel) for offer in offers):
        return apply_product_labels(engine.transport.runtime, offers)
    return offers


def comparison(original,latest):
    a,b=Offer.model_validate(original),Offer.model_validate(latest)
    same=context_equal(a,b)
    units_match = a.price_basis == b.price_basis and not any(legacy_globus_weight_price(row) for row in (original,latest))
    return {'relation':'same_store' if same else 'other_store',
            'price_change_rub':round(b.price_rub-a.price_rub,2) if same and units_match else None,
            'original':original,'alternative_price_rub':b.price_rub if units_match and not same else None,
            'note':'Для сравнения нужна подтверждённая цена в одной единице' if not units_match else (
                'Цена того же филиала' if same else 'Другой филиал: это альтернатива, а не изменение исходной акции')}


def visit_review(route, field, observations, receipt_docs, visits):
    stamp=route.get('calculated_at')
    plan=next(iter(route.get('plans',[])),None)
    if not stamp or not plan or plan['status']!='ok':
        return None
    planned_at=datetime.fromisoformat(stamp)
    stops=[]
    counts={'found':0,'checkout_matches':0,'checkout_differences':0,'not_found':0,'shelf_disagreements':0}
    for stop in plan['stops']:
        store=stop['store']
        key=f"{stop['source']}:{store['id']}"
        rows=[]
        for item in stop['items']:
            state=field.for_offer(item['offer'],observations) or {}
            report=state.get('last_report') or {}
            kind=report.get('kind')
            occurred=report.get('occurred_at') or report.get('reported_at')
            visit_evidence=bool(occurred and datetime.fromisoformat(occurred)>=planned_at and kind!='withdrawn')
            if not visit_evidence:
                bought=next((doc for doc in receipt_docs if datetime.fromisoformat(doc['purchased_at'])>=planned_at
                             and any(line.get('item_id')==item['id'] and line.get('offer') and
                                     line['offer']['id']==item['offer']['id'] and
                                     line['offer']['store']['id']==store['id'] and
                                     line['offer'].get('sales_channel')==item['offer'].get('sales_channel')
                                     for line in doc['lines'])),None)
                if bought:
                    occurred=bought['purchased_at']
                    kind='found'
                    visit_evidence=True
            for label, valid in (
                ('found',{'found','checkout_match','checkout_mismatch'}),('checkout_matches',{'checkout_match'}),
                ('checkout_differences',{'checkout_mismatch'}),('not_found',{'not_found'}),
                ('shelf_disagreements',{'shelf_price_question'})):
                counts[label]+=int(visit_evidence and kind in valid)
            rows.append({'name':item['offer']['name'],'kind':kind if visit_evidence else 'unreported',
                         'observed_at':occurred if visit_evidence else None,
                         'paid_price_rub':report.get('paid_price_rub') if visit_evidence else None})
        mark=visits.get(f'{stamp}|{key}')
        outcome='visited' if any(r['kind']!='unreported' for r in rows) else mark['kind'] if mark else 'unreported'
        stops.append({'source':stop['source'],'store':store,'outcome':outcome,'items':rows,
                      'manual':mark['kind'] if mark else None})
    return {'calculated_at':stamp,'stops':stops,'counts':counts,
            'optional_stops':route.get('optional_stops',[])}


def list_view(engine,list_id):
    from .globus_gallery import PROJECTION_KEY
    from .store_hours import route_access
    data=engine.shopping.list_view(list_id)
    wishes=getattr(engine,'wishlist',None)
    if wishes is None:
        from .wishlist import Wishlist
        wishes=Wishlist(engine.transport.runtime)
    reviewed=wishes.view()['items']
    from .wishlist import key_of,matches_selected_deal
    active={r['key']:r.get('selected_offer') or r['original'] for r in reviewed if r['disposition']=='wishlist'}
    from .catalog_progress import CatalogProgress
    depths=CatalogProgress(engine.transport.runtime).rows()
    receipt_store=Receipts(engine.transport.runtime)
    receipts=receipt_store.checks()
    media=Media(engine)
    feedback=FieldFeedback(engine.transport.runtime)
    states=feedback.states()
    models=resolve_saved_offers(engine,[x['offer'] for x in data['items']])
    for x,o in zip(data['items'],models):
        origin=o.metrics.get('nutrition_observation')
        saved_metrics = x['offer'].get('metrics') or {}
        unresolved = o.source == 'globus' and o.sales_channel == 'direct' and assorted_product(o.name)
        lenta_changed = o.source=='lenta' and o.sales_channel=='lenta_online_pickup' and any(
            saved_metrics.get(key)!=o.metrics.get(key) for key in ('nutrition_evidence','nutrition_observation'))
        gallery_changed = ((PROJECTION_KEY in saved_metrics or PROJECTION_KEY in o.metrics)
                           and saved_metrics.get('product_photo') != o.metrics.get('product_photo'))
        if unresolved or lenta_changed or gallery_changed or (origin and origin != saved_metrics.get('nutrition_observation')):
            x['offer'] = {**x['offer'], 'nutrition': o.nutrition.model_dump(), 'metrics': o.metrics,'warnings':o.warnings}
    candidates=[o for o,x in zip(models,data['items']) if x['recommendation_eligible']]
    candidates += [Offer.model_validate(r['current']) for r in reviewed if r.get('current') and r.get('recommendation_eligible') and allowed(Offer.model_validate(r['current']))]
    for o in models:o.metrics['market']={'status':'no_exact_current_match','other_chain_min_rub':None}
    for o in candidates:o.metrics['access_group']='store' if o.fulfillment=='pickup' else 'address'
    attach_market(candidates)
    history_contexts=engine.price_history.branch_contexts()
    for x,o in zip(data['items'],models):
        x['purchase_channel']=purchase_channel(x['offer'])
        x['route_access']=route_access(o.source,x['offer'].get('store') or {})
        selected=active.get(key_of(x['offer']))
        if selected and legacy_globus_weight_price(selected):
            x['route_issue']=x.get('route_issue') or 'needs_refresh'
        elif selected and not matches_selected_deal(selected,x['offer']):
            x['route_issue']=x.get('route_issue') or 'selected_terms_changed'
        x['catalog_progress']=[r for r in depths if o.store and r['source']==o.source and str(r['store']['id'])==o.store.id and r['channel']==o.sales_channel]
        x['receipt_checks']=[r for r in receipts if r.get('offer') and r['offer']['source']==o.source and r['offer']['id']==o.id and o.store and r['offer']['store']['id']==o.store.id and r['offer']['sales_channel']==o.sales_channel]
        cached=media.cached(o)
        if cached:
            x['media']=cached
        x['photo_status']='exact_package' if cached and cached.get('images') else 'photo_missing'
        matches=[r for r in reviewed if r['disposition']=='wishlist' and same_product(r['original'],x['offer'])]
        exact=[r for r in matches if context_equal(Offer.model_validate(r['original']),o)]
        original=(exact or matches)[0]['original'] if exact or matches else x.get('original_offer',x['offer'])
        x['comparison']=comparison(original,x['offer'])
        original_row=(exact or matches)[0] if exact or matches else None
        x['original_latest']=original_row.get('current') if original_row else None
        x['original_check_status']=original_row.get('check_status') if original_row else None
        x['market']=o.metrics.get('market')
        x['history']=engine.price_history.summarize(o,branch_contexts=history_contexts)
        quote=x['purchase_quote']=checkout_prices(x['offer'],x['quantity'])
        label=verified_nutrition(o,cached)
        x['nutrition_summary']=nutrition_summary(label,unit_rub=quote['best_unit_rub'])
        x['discount_percent']=quote['best_discount_percent'] if not o.price_is_reference_only else None
        x['saving_rub']=round(quote['reference_rub']-quote['unit_rub'],2) if quote['actual_discount_percent'] and not o.price_is_reference_only else None
        x['anomalous_price']=o.price_rub<1 or (x['discount_percent'] or 0)>=95
        x['product_url']=(live_magnit_url(o.id,o.store.id,SearchRequest.model_validate(data['request'])) if o.source=='magnit' and o.store else live_pyaterochka_url(o.id,o.store.id) if o.source=='pyaterochka' and o.store else o.url)
    from .trip_tools import package_info
    for x in data['items']:x['package_info']=package_info(Offer.model_validate(x['offer']))
    data['selected_count']=sum(x.get('selected',True) and not x.get('purchased',False) for x in data['items'])
    data['route_reasons']=REASONS
    data['receipts']=receipt_store.docs(list_id)
    data['visit_review']=visit_review(data.get('route') or {},feedback,states,data['receipts'],data.get('visits') or {})
    data.pop('receipt_routes',None)
    data.pop('visits',None)
    if data.get('route') and not route_current(data,data['route']):
        data['route_stale']=True
    elif data.get('route'):
        from .market import fresh
        for plan in data['route']['plans']:
            for entry in plan.get('alternatives',[]):
                entry['options']=[row for row in entry['options']
                                  if fresh(Offer.model_validate(row['offer']),300)
                                  and not (feedback.for_offer(row['offer'],states) or {}).get('blocks_recommendation')]
    return data


def verified_nutrition(o,content):
    from .catalog_labels import verified_label_origin
    from .models import Nutrition
    evidence = o.metrics.get('nutrition_evidence')
    if isinstance(evidence,dict) and evidence.get('state')=='conflicting':
        return o.model_copy(update={'nutrition':Nutrition()})
    if verified_label_origin(o):
        return o
    data=(content or {}).get('nutrition')
    if not data:
        return o
    label=Nutrition.model_validate(data)
    if label.basis!='unknown' and any(getattr(label,k) is not None for k in ('kcal','protein','fat','carbs')):
        return o.model_copy(update={'nutrition':label})
    return o


def nutrition_summary(o,*,unit_rub=None):
    from .catalog_labels import verified_label_origin
    n=o.nutrition
    same_basis=(n.basis,o.amount_unit) in {('100g','g'),('100ml','ml')}
    amount=o.edible_amount_g if n.mass_scope=='edible' else o.amount
    factor=amount/100 if amount and same_basis else None
    protein=n.protein*factor if factor and n.protein is not None else None
    price=o.price_rub if unit_rub is None else unit_rub
    if o.price_basis in {'kg','liter'}:
        protein=n.protein*10 if (o.price_basis,n.basis) in {('kg','100g'),('liter','100ml')} and n.protein else None
    volume=1000 if o.price_basis=='liter' else o.amount if o.amount_unit=='ml' and o.price_basis in {'package','piece'} else None
    per_protein=round(price/protein,4) if protein and protein>0 else None
    result={'label':n.model_dump(),'package_kcal':round(n.kcal*factor,2) if factor and n.kcal is not None else None,
            'price_per_10g_protein_rub':round(price*10/protein,2) if per_protein is not None else None,
            'price_per_g_protein_rub':per_protein,'price_per_ml_rub':round(price/volume,4) if volume else None,
            'comparable_basis':factor is not None,'fiber_status':'unknown' if n.fiber is None else 'observed',
            'note':'На упаковку считаем только при совпадении единиц этикетки и фасовки. Неизвестное значение не равно нулю.'}
    if origin := verified_label_origin(o):
        result['observation']={key:origin[key] for key in ('scope','observed_at','source_url','cache_hit') if key in origin}
    return result


class Media:
    def __init__(self,engine):
        self.engine=engine
        self.root=engine.transport.runtime/'product-media'
        self.root.mkdir(exist_ok=True)

    @staticmethod
    def verified_cache_photo(o):
        from .globus_gallery import PROJECTION_KEY
        from .lenta import PICKUP_CHANNEL
        from .product_media import saved_photo

        if PROJECTION_KEY in o.metrics or (o.source=='lenta' and o.sales_channel==PICKUP_CHANNEL):
            return (saved_photo(o) or {}).get('verification')
        return None

    def key(self,o):
        from .product_media import saved_photo
        from .ranking import normalized_address

        identity = [o.source,o.id,o.name,o.amount,o.amount_unit]
        if o.store and (proof := self.verified_cache_photo(o)):
            identity.extend([o.store.id,normalized_address(o.store.address),proof['url'],proof['sha256']])
        elif o.source == 'krasnoe_beloe' and (photo := saved_photo(o)):
            identity.append(photo['images'][0])
        return hashlib.sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()

    def cached(self,o):
        from .product_media import package_matches,photo_binding,saved_photo
        key=self.key(o)
        try:
            result=json.loads((self.root/(key+'.json')).read_text())
        except (ValueError,OSError):
            result={}
        title=self.package_title(result)
        if not package_matches(o,result.get('id'),title,package_measure=result.get('package_measure')):
            result={}
        photo=photo_binding(o,result.get('id'),title,result.get('images') or [],result.get('observed_at'),
                            package_measure=result.get('package_measure'))
        if not photo:
            photo=saved_photo(o)
        if not photo:
            return {**result,'status':'photo_missing','images':[]} if result else None
        originals=photo['images']
        filename=result.get('cached_image')
        if filename not in {key+ext for ext in ('.jpg','.png','.webp')} or not (self.root/filename).is_file():
            filename=None
        return {**result,**photo,'primary_url':originals[0],'cached_image':filename,
                'images':['/api/product-images/'+filename] if filename else originals}

    @staticmethod
    def package_title(result):
        from .normalize import amount_from_name
        title=result.get('name') or ''
        if amount_from_name(title)[0] is None and result.get('package_quantity'):
            title+=' '+result['package_quantity']
        return title

    async def download(self,o,url):
        from .globus_gallery import PROJECTION_KEY
        from .product_media import image_url
        if not image_url(o.source,url):
            return None
        proof = self.verified_cache_photo(o)
        if (PROJECTION_KEY in o.metrics and not proof) or (proof and proof['url']!=url):
            return None
        signatures={'image/jpeg':('.jpg',(b'\xff\xd8\xff',)),
                    'image/png':('.png',(b'\x89PNG\r\n\x1a\n',)),
                    'image/webp':('.webp',(b'RIFF',))}
        try:
            async with self.engine.transport.http.stream('GET',url,timeout=8,follow_redirects=False) as response:
                response.raise_for_status()
                mime=response.headers.get('content-type','').split(';')[0]
                if mime not in signatures:
                    return None
                content=bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content)>1_500_000:
                        return None
            ext,magic=signatures[mime]
            if not content.startswith(magic) or (mime=='image/webp' and content[8:12]!=b'WEBP'):
                return None
            if proof and hashlib.sha256(content).hexdigest()!=proof['sha256']:
                return None
            filename=self.key(o)+ext
            self.write_file(filename,content)
            return {'cached_image':filename,'mime':mime}
        except (httpx.HTTPError,OSError):
            return None

    def write_file(self,name,value):
        import os
        from tempfile import NamedTemporaryFile
        with NamedTemporaryFile(dir=self.root,delete=False) as out:
            temp=Path(out.name)
            try:
                out.write(value)
                out.close()
                os.replace(temp,self.root/name)
            finally:
                temp.unlink(missing_ok=True)

    async def detail(self,o):
        from .live_product import product_content,read_x5_product
        from .product_media import package_matches,photo_binding
        from .transport import NetworkBlocked
        result={}
        cached=self.cached(o)
        path=self.root/(self.key(o)+'.json')
        if cached and cached.get('sections') and path.is_file() and time.time()-path.stat().st_mtime<21600:
            return cached
        if o.store and o.sales_channel in {'direct','magnit_in_store','magnolia_online_pickup'}:
            try:
                if o.source=='magnit':
                    from .selected_refresh import magnit_store_type
                    st=magnit_store_type(o) or '1'
                    data=await self.engine.transport.json(
                        f'https://magnit.ru/webgate/v2/goods/{o.id}/stores/{o.store.id}',
                        params={'storetype':st,'catalogtype':'1'})
                    result=product_content(data,o.id)
                elif o.source=='pyaterochka':
                    result=await read_x5_product(self.engine.transport,o.id,o.store.id)
                elif o.source=='magnolia' and o.store_context_verified:
                    from .magnolia import Magnolia, product_path, select_pickup, parse_selected_product
                    from .product_media import saved_photo
                    if product := product_path(o.url):
                        async with Magnolia(self.engine.transport).client() as client:
                            await select_pickup(client,o.store)
                            response = await client.get(product)
                            response.raise_for_status()
                        if product_path(str(response.url)) and (item := parse_selected_product(response.text,o,now())):
                            result = {'id':item.catalog_product_id,'name':item.name,'observed_at':item.observed_at,
                                      'nutrition':item.nutrition.model_dump(),
                                      'images':(saved_photo(item) or {}).get('images',[])}
            except (httpx.HTTPError,NetworkBlocked,ValueError,TypeError):
                return cached or {'status':'unavailable','images':[]}
        title=self.package_title(result)
        if not result or not package_matches(o,result.get('id'),title):
            return cached or {'status':'variant_not_verified' if result else 'not_supported','images':[]}
        photo=photo_binding(o,result.get('id'),title,result.get('images') or [],result.get('observed_at'))
        if photo:
            result.update(photo)
            if cached and cached.get('cached_image') and cached['primary_url']==photo['images'][0]:
                result.update(cached_image=cached['cached_image'],mime=cached['mime'])
            else:
                result.update(await self.download(o,photo['images'][0]) or {})
            self.save(o,result)
            return self.cached(o) or result
        if cached:
            return {**result,**cached}
        result={**result,'status':'photo_missing','images':[]}
        self.save(o,result)
        return result

    def save(self,o,result):
        self.write_file(self.key(o)+'.json',json.dumps(result,ensure_ascii=False).encode())
        self.prune()

    async def prepare(self,items):
        offers=[(item,Offer.model_validate(item['offer'])) for item in items[:60]]
        magnit_budget=8
        x5_budget=1
        magnolia_budget=3
        async def cache(item,o):
            nonlocal magnit_budget,x5_budget,magnolia_budget
            result=self.cached(o)
            if not result and o.store:
                if o.source=='magnit' and magnit_budget:
                    magnit_budget-=1
                    result=await self.detail(o)
                elif o.source=='pyaterochka' and x5_budget:
                    x5_budget-=1
                    result=await self.detail(o)
                elif o.source=='magnolia' and magnolia_budget:
                    magnolia_budget-=1
                    result=await self.detail(o)
            if not result or result.get('status')!='exact_package':
                return
            if result and not result.get('cached_image'):
                if saved:=await self.download(o,result['primary_url']):
                    self.save(o,{**result,**saved,'id':str(o.catalog_product_id or o.id)})
                    result=self.cached(o)
            if result:
                item['media']=result

        try:
            async with asyncio.timeout(18):
                for offset in range(0,len(offers),6):
                    await asyncio.gather(*(cache(item,o) for item,o in offers[offset:offset+6]))
        except TimeoutError:
            pass

    def prune(self):
        files=sorted(self.root.glob('*.json'),key=lambda p:p.stat().st_mtime)
        for stale in files[:-180]:
            for path in self.root.glob(stale.stem+'.*'):
                path.unlink(missing_ok=True)
def frozen(x):
    name=x['offer']['name'].lower()
    return any(s in name for s in ('морожен','заморож','пельмен','сорбет'))


def route_stock(item):
    return item.get('route_validation',{}).get('quantity',item['offer'].get('stock'))


def stop_priority(item):
    return (item.get('priority',2),item['purchase_quote']['actual_discount_percent'] or 0)


async def route_lists(data,*,max_distance_m=3000,discounts_only=True,purchase_mode='store_or_pickup',
                      start_zone=None,end_zone=None,include_geometry=False,transport=None,client=None,departure=None):
    from .store_hours import opening_status, route_access
    from .field_feedback import recent_visit
    from .route_geometry import (MAX_APPROACH_METRES, navigation_link, walking_coordinates,
                                 walking_geometry, walking_snap_distances)
    from datetime import datetime,timedelta,timezone

    departure=departure or datetime.now(timezone.utc)
    accepted=[]; skipped=[]; optional=[]; restricted={}
    def skip(item,reason):
        skipped.append({'id':item['id'],'name':item['offer']['name'],'reason':reason})

    for item in data['items']:
        if not item.get('selected',True) or item.get('purchased',False):
            continue
        item={**item,'purchase_quote':checkout_prices(item['offer'],item['quantity'])}
        if reason:=item_issue(item,purchase_mode,discounts_only=discounts_only):
            skip(item,reason)
        else:
            offer=item['offer'];store=offer['store']
            access=route_access(offer['source'],store)
            if access['status']=='restricted':
                key=(offer['source'],store['id'])
                entry=restricted.setdefault(key,{'store':store,'access':access,'reason':'restricted_access','items':[]})
                entry['items'].append({'id':item['id'],'name':offer['name']})
                skip(item,'restricted_access')
            else:
                accepted.append(item)
    optional.extend(restricted.values())
    if purchase_mode=='in_store':
        magnit=[x for x in accepted if x['offer']['source']=='magnit']
        proofs=await verify_magnit(transport,magnit) if transport is not None else {}
        validated=[]
        for item in accepted:
            if item['offer']['source']!='magnit':
                validated.append(item)
                continue
            proof=proofs.get(item['id'],{'reason':'catalog_check_failed'})
            if 'reason' in proof:skip(item,proof['reason'])
            else:validated.append({**item,'route_validation':proof})
        accepted=validated
    groups={}
    for x in accepted:
        groups.setdefault((x['offer']['source'],x['offer']['store']['id']),[]).append(x)

    def supports_detour(item):
        found=(item.get('field_feedback') or {}).get('last_report')
        if recent_visit(found,departure) and found['kind'] in {'found','checkout_match'}:
            return True
        stock=route_stock(item)
        return stock is not None and stock>3

    for key,rows in list(groups.items()):
        store=rows[0]['offer']['store']
        access=route_access(key[0],store)
        reason=None
        if not any(supports_detour(x) for x in rows):
            if all(shelf_assessment({**x['offer'],'stock':route_stock(x)})['low_catalog_quantity'] for x in rows):
                reason='only_low_catalog_stock'
            elif purchase_mode=='in_store':
                reason='weak_shelf_evidence'
        if reason:
            optional.append({'store':store,'access':access,'reason':reason,
                             'items':[{'id':x['id'],'name':x['offer']['name']} for x in rows]})
            for x in rows:skip(x,reason)
            del groups[key]
    base={'skipped':skipped,'optional_stops':optional,'plans':[]}
    if not groups:
        return {**base,'status':'no_fresh_selected_items'}
    if len(groups)>6:
        return {**base,'status':'too_many_stores','message':'Выберите до шести магазинов для одного маршрута'}

    start_zone=start_zone or data.get('start_zone','home')
    end_zone=end_zone or start_zone
    keys=list(groups)
    def endpoint(zone):
        location=location_for(zone)
        return {'latitude':location.latitude,'longitude':location.longitude,'address':location.address}

    nodes=[endpoint(start_zone)]+[groups[key][0]['offer']['store'] for key in keys]
    end_index=0
    if end_zone!=start_zone:
        end_index=len(nodes)
        nodes.append(endpoint(end_zone))
    owned=client is None
    client=client or httpx.AsyncClient(timeout=20)
    try:
        response=await client.get(FOOT_ROUTER+'/table/v1/foot/'+walking_coordinates(nodes),
                                  params={'annotations':'distance,duration'})
        raw=response.raise_for_status().json()
        matrix=raw['distances']; durations=raw.get('durations')
        if raw.get('code')!='Ok' or len(matrix)!=len(nodes):
            raise ValueError('Нет матрицы')
        snap = walking_snap_distances(raw,len(nodes))
        if any(snap[i] is not None and snap[i] > MAX_APPROACH_METRES for i in {0,end_index}):
            return {**base,'status':'routing_unavailable','message':'Пешеходный путь не подтвердил точку начала или финиша.'}
        from .preferences import EXCLUDED_SOURCES, EXCLUDED_SALES_CHANNELS

        def market_saving(item):
            market=item.get('market') or {}; peer=market.get('cheapest_alternative') or {}
            baseline=market.get('other_chain_min_rub')
            try:age=(departure-datetime.fromisoformat(peer['observed_at'].replace('Z','+00:00'))).total_seconds()
            except (KeyError,ValueError,TypeError):return None
            if (market.get('status')!='matched' or baseline is None or baseline!=peer.get('price_rub') or not 0<=age<=300
                or peer.get('cache_hit') or peer.get('availability')=='unavailable' or peer.get('stock')==0
                or peer.get('source') in EXCLUDED_SOURCES or peer.get('sales_channel') in EXCLUDED_SALES_CHANNELS):
                return None
            return baseline*item['quantity']-item['purchase_quote']['total_rub']

        def leg_time(a,b):
            value=durations[a][b] if durations else None
            return value if isinstance(value,(int,float)) and math.isfinite(value) and value>=0 else None

        profiles={}
        bad_approaches=set()
        for i,key in enumerate(keys,1):
            rows=groups[key];store=nodes[i]
            if snap[i] is not None and snap[i] > MAX_APPROACH_METRES:
                bad_approaches.add(i)
                reason='pedestrian_approach_unverified'
                access={'status':'unknown','note':f'Пешеходный путь привязался в {round(snap[i])} м от магазина. Вход не подтверждён.'}
                optional.append({'store':store,'access':access,'reason':reason,
                                 'items':[{'id':x['id'],'name':x['offer']['name']} for x in rows]})
                for item in rows:skip(item,reason)
                continue
            savings=[value for x in rows if (value:=market_saving(x)) is not None]
            highlight=max((x for x in rows if supports_detour(x)),key=stop_priority,default=max(rows,key=stop_priority))
            profiles[i]={'source':key[0],'store':store,'items':rows,
                         'hours_source':(store.get('opening_hours') or {}).get('source_url'),
                         'approach_snap_m':round(snap[i]) if snap[i] is not None else None,
                         'access':route_access(key[0],store),'reason_item':highlight['offer']['name'],
                         'known_market_saving_rub':round(sum(savings),2) if savings else None,
                         'market_compared_items':len(savings),
                         'priority_points':sum(x.get('priority',2) for x in rows)}

        def stops_for(path):
            stops=[]; elapsed=0
            for previous,i,following in zip(path,path[1:],path[2:]):
                segment=leg_time(previous,i)
                elapsed=elapsed+segment if elapsed is not None and segment is not None else None
                arrival=departure+timedelta(seconds=elapsed) if elapsed is not None else None
                store=nodes[i]
                status=opening_status(store,arrival) if arrival else {
                    'opening_status':'unknown','opening_note':'Время прихода не рассчитано'}
                if arrival and (status['opening_status']=='closed' or
                                opening_status(store,arrival+timedelta(minutes=10))['opening_status']=='closed'):
                    return None
                bypass=matrix[previous][following]
                onward=leg_time(i,following); direct=leg_time(previous,following)
                extra_seconds=round(max(0,segment+onward-direct)) if all(x is not None for x in (segment,onward,direct)) else None
                stops.append({**profiles[i],**status,
                              'arrival_at':arrival.isoformat() if arrival else None,'walking_leg_seconds':segment,
                              'extra_distance_m':round(max(0,matrix[previous][i]+matrix[i][following]-bypass)) if bypass is not None else None,
                              'extra_walking_seconds':extra_seconds})
                if elapsed is not None:elapsed+=600
            return stops

        def plan(ids,label):
            frozen_ids=[i for i in ids if any(frozen(x) for x in groups[keys[i-1]])]
            candidates=[]
            for order in permutations(ids):
                if frozen_ids and order[-1] not in frozen_ids:
                    continue
                path=(0,)+order+(end_index,)
                legs=[matrix[a][b] for a,b in zip(path,path[1:])]
                if any(v is None or not math.isfinite(v) or v<0 for v in legs):
                    continue
                if (stops:=stops_for(path)) is not None:
                    candidates.append((sum(legs),path,stops))
            if not candidates:
                return None
            metres,path,stops=min(candidates,key=lambda x:(x[0],x[1]))
            items=[x for stop in stops for x in stop['items']]
            leg_seconds=[leg_time(a,b) for a,b in zip(path,path[1:])]
            seconds=sum(leg_seconds) if all(x is not None for x in leg_seconds) else None
            compared=sum(stop['market_compared_items'] for stop in stops)
            verified=sum(stop['known_market_saving_rub'] or 0 for stop in stops)
            priority=sum(stop['priority_points'] for stop in stops)
            return {'priority_points':priority,'known_market_saving_rub':round(verified,2) if compared else None,
                    'market_compared_items':compared,'route_value_score':priority*100+verified-metres/20,
                    'label':label,'status':'ok' if metres<=max_distance_m else 'over_budget','distance_m':round(metres),
                    'duration_seconds':seconds,'trip_seconds':round(seconds+600*len(stops)) if seconds is not None else None,
                    'distance_kind':'walking_matrix','stops':stops,'item_count':len(items),
                    'total_rub':round(sum(x['purchase_quote']['total_rub'] for x in items),2),
                    'seller_saving_rub':round(sum(max(0,(x['purchase_quote']['reference_rub'] or 0)*x['quantity']
                                                      -x['purchase_quote']['total_rub']) for x in items),2),
                    'map_url':navigation_link([nodes[i] for i in path]),'_path':path}

        indices=tuple(i for i in range(1,len(keys)+1) if i not in bad_approaches)
        if not indices:
            return {**base,'status':'routing_unavailable','message':'Не удалось подтвердить пешеходный подход к выбранным магазинам.'}
        singles=[p for index in indices if (p:=plan((index,),'Короткий маршрут'))]
        viable_singles=[p for p in singles if p['status']=='ok']
        combinations_plans=viable_singles.copy()
        for n in range(2,min(3,len(keys))+1):
            for ids in combinations(indices,n):
                if (candidate:=plan(ids,'Рекомендуемый маршрут')) and candidate['status']=='ok':
                    combinations_plans.append(candidate)
        all_plan=plan(tuple(indices),'Собрать всё')
        if all_plan and all_plan['status']=='ok':
            combinations_plans.append(all_plan)
        best=max(combinations_plans,key=lambda p:(p['route_value_score'],-p['distance_m']),default=None)
        if best:
            best={**best,'label':'Рекомендуемый маршрут'}
        # The short route keeps one of the useful stops with the highest user priority.
        short=max(viable_singles,key=lambda p:(p['priority_points'],-p['distance_m']),default=None)
        plans=[]
        for candidate in (best,short,all_plan):
            if candidate and not any(p['_path']==candidate['_path'] for p in plans):
                plans.append(candidate)
        if include_geometry:
            geometries=await asyncio.gather(*(walking_geometry(client,[nodes[i] for i in p['_path']])
                                              for p in plans if p['status']=='ok'))
            for p,geometry in zip((p for p in plans if p['status']=='ok'),geometries):
                p['geometry']=geometry
        for p in plans:
            del p['_path']
        reachable={(stop['source'],stop['store']['id']) for p in (*singles,*combinations_plans,*([all_plan] if all_plan else []))
                   for stop in p['stops']}
        unavailable={i for i in indices if keys[i-1] not in reachable}
        for index in sorted(unavailable):
            for row in groups[keys[index-1]]:
                skip(row,'store_unreachable_at_arrival')
        status='ok' if best else 'over_budget' if plans else 'no_walk_in_window'
        return {**base,'status':status,'plans':plans,'list_version':data['version'],'calculated_at':now(),
                'start_zone':start_zone,'end_zone':end_zone,
                'note':'На каждую остановку заложено 10 минут. Часы проверяются к приходу. Остатки взяты из каталога, доступ к входу указан отдельно.'}
    except (ValueError,KeyError,IndexError,TypeError,httpx.HTTPError):
        return {**base,'status':'routing_unavailable','distance_kind':'unknown'}
    finally:
        if owned:await client.aclose()


class RouteRequest(BaseModel):
    max_distance_m:int=Field(default=3000,ge=200,le=10000)
    discounts_only:bool=True
    purchase_mode:PurchaseMode='in_store'
    start_zone:Literal['home','pokra']|None=None
    end_zone:Literal['home','pokra']|None=None

class FallbackRequest(BaseModel):
    list_id:str
    item_id:str
    budget_seconds:int=55
    max_requests:int=30

class Ack(BaseModel):
    event_ids:list[str]=Field(max_length=1000)


class VisitMark(BaseModel):
    source: str
    store_id: str
    route_calculated_at: str
    kind: Literal['visited','not_visited']


class ReceiptChoice(BaseModel):
    candidate: int = Field(ge=0)


class ItemReviewRequest(BaseModel):
    list_id:str
    item_id:str
    budget_seconds:int=45
    max_requests:int=4


def install(app,engine):
    router=APIRouter();media=Media(engine);ledger=Ledger(engine.transport.runtime)
    pdf_lock=asyncio.Lock()
    def get(list_id):
        try:return list_view(engine,list_id)
        except ValueError as e:raise HTTPException(404,str(e)) from None
    def entry(list_id,item_id):
        found=next((x for x in engine.shopping.read('lists',list_id)['items'] if x['id']==item_id),None)
        if not found:raise HTTPException(404,'Товар не найден')
        return resolve_saved_offers(engine,[found['offer']])[0]
    @router.get('/lists/{list_id}',response_class=HTMLResponse)
    async def page(list_id:str):
        get(list_id)
        return HTMLResponse(Path(__file__).with_name('shopping_list.html').read_text(),headers={'Cache-Control':'no-store'})
    @router.get('/api/lists/{list_id}')
    async def details(list_id:str):return get(list_id)
    @router.post('/api/lists/{list_id}/items/{item_id}/field-report')
    async def field_report(list_id:str,item_id:str,request:FieldReport):
        try:
            result=FieldFeedback(engine.transport.runtime).record(entry(list_id,item_id),request)
        except ValueError as e:raise HTTPException(409,str(e)) from None
        engine.shopping.mutate_list(list_id,lambda current:current.update(route_stale=True))
        return {'feedback':result,'list':get(list_id)}
    async def run_fallback(request):
        from .trip_tools import fallback
        return await fallback(engine,get(request.list_id),request.item_id)
    from .jobs import SearchJobs
    fallback_jobs=SearchJobs(run_fallback,capacity=1,storage_path=engine.transport.runtime/'fallback-jobs.sqlite3')
    app.state.fallback_jobs=fallback_jobs
    @router.post('/api/lists/{list_id}/items/{item_id}/fallback')
    async def alternative(list_id:str,item_id:str):
        entry(list_id,item_id)
        return await fallback_jobs.start(FallbackRequest(list_id=list_id,item_id=item_id),wait_seconds=0)
    @router.get('/api/fallback-jobs/{job_id}')
    async def fallback_job(job_id:str):return await fallback_jobs.poll(job_id,wait_seconds=5)

    @router.post('/api/lists/{list_id}/receipts')
    async def receipt(list_id:str,request:Receipt):
        try:
            data=engine.shopping.read('lists',list_id)
            return Receipts(engine.transport.runtime).reconcile(
                request,[*recommendations(data),*data['items']],list_id=list_id)
        except ValueError as e:
            raise HTTPException(409,str(e)) from None

    @router.post('/api/lists/{list_id}/receipts/{receipt_id}/lines/{line}')
    async def resolve_receipt(list_id:str,receipt_id:str,line:int,request:ReceiptChoice):
        try:
            return Receipts(engine.transport.runtime).resolve(list_id,receipt_id,line,request.candidate)
        except ValueError as e:
            raise HTTPException(409,str(e)) from None

    @router.post('/api/lists/{list_id}/visits')
    async def mark_visit(list_id:str,request:VisitMark):
        def save(current):
            route=current.get('route') or {}
            plan=next(iter(route.get('plans',[])),{})
            if route.get('calculated_at')!=request.route_calculated_at or not any(
                stop['source']==request.source and str(stop['store']['id'])==request.store_id
                for stop in plan.get('stops',[])):
                raise ValueError('Остановка изменилась. Обновите список')
            key=f'{request.route_calculated_at}|{request.source}:{request.store_id}'
            current.setdefault('visits',{})[key]={**request.model_dump(),'recorded_at':now()}
        try:
            engine.shopping.mutate_list(list_id,save)
        except ValueError as e:
            raise HTTPException(409,str(e)) from None
        return get(list_id)

    @router.post('/api/lists/{list_id}/walk')
    async def walking(list_id:str,request:RouteRequest):
        from .store_hours import refresh_route_hours
        data=get(list_id)
        await refresh_route_hours(engine,data)
        result=await route_lists(data,transport=engine.transport,include_geometry=True,**request.model_dump())
        valid=[p for p in result['plans'] if p['status']=='ok']
        if valid and any(x.get('priority')==3 and x['offer']['source'] in {'magnit','pyaterochka'}
                         for stop in valid[0]['stops'] for x in stop['items']):
            from .trip_tools import preflight_variants
            valid[0]['alternatives']=await preflight_variants(engine.transport,valid[0])
        result.update(list_version=data['version']+1,purchase_mode=request.purchase_mode,
                      discounts_only=request.discounts_only,calculated_at=now())
        def save(current):
            if current.get('version',0)!=data['version']:
                raise SelectionConflict('Во время расчёта изменился список. Пересчитайте маршрут.')
            previous=current.get('route') or {}
            last=next(iter(previous.get('plans',[])),{})
            if last.get('status')=='ok' and previous.get('calculated_at'):
                saved_stops=[{'items':[{k:item[k] for k in ('id','offer','quantity')} for item in stop['items']]}
                             for stop in last['stops']]
                record={'calculated_at':previous['calculated_at'],'plans':[{'status':'ok','stops':saved_stops}]}
                current['receipt_routes']=[*current.get('receipt_routes',[])[-7:],record]
            current['route']=result;current['route_stale']=False
        try:engine.shopping.mutate_list(list_id,save)
        except SelectionConflict as exc:raise HTTPException(409,str(exc)) from None
        return result
    @router.get('/api/lists/{list_id}/items/{item_id}/detail')
    async def product(list_id:str,item_id:str):
        o=entry(list_id,item_id)
        try:content=await asyncio.wait_for(media.detail(o),70)
        except Exception:content={'status':'unread','images':[],'message':'Фото сейчас не прочитано'}
        o=verified_nutrition(o,content)
        return {'product':o.model_dump(),'content':content,'nutrition':nutrition_summary(o),'ingredients_status':'observed' if o.ingredients or any(s.get('title')=='Состав' for s in content.get('sections',[])) else 'unknown'}
    async def read_reviews(request):
        from .product_review import review
        o=entry(request.list_id,request.item_id)
        sid=engine._save_snapshot(SearchRequest(query=o.name[:150],sources=[o.source]),[SourceResult(source=o.source,status='partial',offers=[o])])
        return await review(engine,sid,o.source,o.id)
    review_jobs=SearchJobs(read_reviews,capacity=2,storage_path=engine.transport.runtime/'item-review-jobs.sqlite3')
    app.state.item_review_jobs=review_jobs

    @router.post('/api/lists/{list_id}/items/{item_id}/reviews')
    async def reviews(list_id:str,item_id:str,wait_seconds:float=Query(15,ge=0,le=20)):
        entry(list_id,item_id)
        return await review_jobs.start(ItemReviewRequest(list_id=list_id,item_id=item_id),wait_seconds=wait_seconds)

    @router.get('/api/item-review-jobs/{job_id}')
    async def review_status(job_id:str):
        return await review_jobs.poll(job_id,wait_seconds=5)

    @router.get('/api/product-images/{filename}')
    async def image(filename:str):
        import re
        from fastapi.responses import FileResponse
        if not re.fullmatch(r'[0-9a-f]{64}\.(?:jpg|png|webp)',filename) or not (media.root/filename).is_file():raise HTTPException(404,'Фото отсутствует')
        return FileResponse(media.root/filename,headers={'Cache-Control':'private,max-age=86400'})
    @router.get('/api/lists/{list_id}/export')
    async def export(list_id:str):
        data=get(list_id);data['items']=[x for x in data['items'] if x.get('selected',True)]
        await media.prepare(data['items'])
        used=0
        for x in data['items']:
            cached=x.get('media') or {};filename=cached.get('cached_image')
            if filename and (media.root/filename).is_file():
                raw=(media.root/filename).read_bytes()
                if used+len(raw)<=8_000_000:
                    url='data:'+cached['mime']+';base64,'+base64.b64encode(raw).decode();used+=len(raw)
                    x['media']={**cached,'images':[url]}
                else:x['media']={**cached,'images':[]}
            else:x['media']={**cached,'images':[]}
        # Route cards resolve by stable item ID; remove duplicate embedded products.
        if data.get('route') and not data.get('route_stale'):
            for p in data['route'].get('plans',[]):
                for s in p['stops']:s['items']=[{'id':x['id']} for x in s['items'] if any(i['id']==x['id'] for i in data['items'])]
        elif data.get('route'):
            data['route']={**data['route'],'plans':[]}
        data['exported_at']=now()
        payload=json.dumps(data,ensure_ascii=False).replace('<','\\u003c')
        page=Path(__file__).with_name('shopping_list.html').read_text().replace('<script>','<script>window.EXPORTED_DATA='+payload+';</script><script>',1)
        return HTMLResponse(page,headers={'Content-Disposition':'attachment; filename="shopping-offline.html"','Cache-Control':'no-store'})
    @router.get('/api/lists/{list_id}/export.pdf')
    async def export_pdf(list_id:str,route_only:bool=False):
        import os
        from fastapi.responses import FileResponse
        data=get(list_id)
        route=data.get('route')
        if route_only or route:
            if not route_current(data,route):
                raise HTTPException(409,'Маршрут устарел. Обновите цены и пересчитайте прогулку.')
            plan=next((p for p in route['plans'] if p['status']=='ok'),None)
            if not plan:
                raise HTTPException(409,'В списке пока нет рассчитанного маршрута.')
            data['export_plan']=plan
        eligible=({row['id'] for stop in data['export_plan']['stops'] for row in stop['items']}
                  if data.get('export_plan') else {x['id'] for x in data['items'] if x.get('selected',True) and not x.get('purchased')})
        await media.prepare([x for x in data['items'] if x['id'] in eligible])
        local_python=engine.transport.runtime/'pdf-python'
        python=Path(os.environ.get('GROCERY_PDF_PYTHON',local_python if local_python.is_file() else sys.executable))
        if not python.is_file():raise HTTPException(503,'Средство экспорта PDF недоступно; скачайте HTML-копию')
        directory=engine.transport.runtime/'exports';directory.mkdir(exist_ok=True)
        key=hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:24]
        target=directory/(key+'.pdf')
        async with pdf_lock:
            process=await asyncio.create_subprocess_exec(str(python),str(Path(__file__).with_name('pdf_export.py')),str(media.root.resolve()),str(target.resolve()),stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
            try:_,error=await asyncio.wait_for(process.communicate(json.dumps(data,ensure_ascii=False).encode()),30)
            except asyncio.TimeoutError:
                process.kill();await process.wait();raise HTTPException(503,'Экспорт не завершился; HTML-копия доступна') from None
            if process.returncode:raise HTTPException(503,'PDF не создан; HTML-копия доступна')
            target.chmod(0o600)
            for old in sorted(directory.glob('*.pdf'),key=lambda p:p.stat().st_mtime)[:-30]:old.unlink(missing_ok=True)
        if data.get('export_plan') and not route_current(get(list_id),route):
            raise HTTPException(409,'Список изменился при экспорте. Пересчитайте маршрут.')
        return FileResponse(target,media_type='application/pdf',filename='shopping.pdf',headers={'Cache-Control':'no-store'})
    @router.get('/api/notifications')
    async def notifications():return ledger.pending()
    @router.post('/api/notifications/presented')
    async def presented(request:Ack):return ledger.presented(request.event_ids)
    @router.post('/api/notifications/delivery-test')
    async def delivery_test():return ledger.delivery_test()
    @router.post('/api/notifications/not-seen')
    async def not_seen(request:Ack):return ledger.not_seen(request.event_ids)
    @router.post('/api/notifications/ack')
    async def acknowledge(request:Ack):return ledger.acknowledge(request.event_ids)
    @router.get('/notifications',response_class=HTMLResponse)
    async def notification_page():return HTMLResponse(Path(__file__).with_name('notifications.html').read_text(),headers={'Cache-Control':'no-store'})
    app.include_router(router)
    return media
