"""Bounded same-SKU fallback and truthful package identification."""
import asyncio
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
from .models import Offer,SearchRequest
from .selected_refresh import context_equal, read_magnit, refresh, same_variant
from .field_feedback import FieldFeedback, route_item_issue, route_store_issues
from .market import canonical_text, fresh
from .providers import Magnit
from .walking import FOOT_ROUTER
from .zones import location_for


def package_info(o):
    title=o.name.lower()
    categories=[('Напитки',('напиток','квас','вода','кола','кофе','сок')),('Сладости',('шоколад','печенье','батончик','конфет','зефир')),
                ('Замороженные продукты',('мороженое','заморож')),('Молочные продукты',('творог','йогурт','молоко','сыр')),
                ('Хозяйственные товары',('порошок','моющ','шампунь','гель для','салфет'))]
    department=next((name for name,terms in categories if any(x in title for x in terms)),None)
    gtin=o.gtin if o.gtin_verified else None
    valid=gtin and gtin.isdigit() and len(gtin) in (8,12,13,14) and sum(int(n)*(3 if i%2 else 1) for i,n in enumerate(reversed(gtin)))%10==0
    return {'exact_name':o.name,'amount':o.amount,'unit':o.amount_unit,'sku':o.id,'barcode':gtin if valid else None,
            'barcode_status':'verified' if valid else 'not_available','department':department,
            'department_basis':'Предположение по названию; расположение полки неизвестно' if department else 'Отдел неизвестен'}


async def magnit_branch_variants(transport, original, feedback, states):
    if original.sales_channel != 'magnit_in_store' or not original.store_context_verified:
        return []
    from .live_product import parse_branch
    from .magnit_scan import validated_page
    from .wishlist import matches_selected_deal

    try:
        facts=original.metrics.get('magnit_variant') or {}
        anchor = original if original.brand and facts.get('categories') and fresh(original,300) and not original.cache_hit else await read_magnit(transport, original)
        if not anchor or not anchor.brand or not anchor.amount or not same_variant(original, anchor):
            return []
        categories=set((anchor.metrics.get('magnit_variant') or {}).get('categories',[]))
        if not categories:
            return []
        code = anchor.store.id
        store_type = (parse_qs(urlsplit(anchor.url or '').query).get('shopType') or [None])[0]
        if store_type not in Magnit.OFFLINE_TYPES.values():
            return []
        data = await Magnit(transport).post('/webgate/v2/goods/search', {
            'term':anchor.brand, 'pagination':{'limit':40,'offset':0},
            'sort':{'order':'asc','type':'price'}, 'includeAdultGoods':False,
            'storeCode':code, 'storeType':store_type, 'catalogType':'1'})
        rows, _, _ = validated_page(data, code, 0, set())
        brand = canonical_text(anchor.brand).strip()
        brand_pattern = re.compile(r'(?<!\w)' + re.escape(brand) + r'(?!\w)')
        candidates = []
        for row in rows:
            sku = str(row['id'])
            if sku == anchor.id or row.get('isForAdults') or row.get('pickupOnly'):
                continue
            if not brand_pattern.search(canonical_text(row.get('name'))):
                continue
            parsed = parse_branch(row, sku, anchor.store, store_type)['offer']
            if parsed and (parsed['amount'], parsed['amount_unit']) == (anchor.amount, anchor.amount_unit):
                candidates.append(Offer.model_validate(parsed))
            if len(candidates) == 3:
                break
        variants = []
        for candidate in candidates:
            checked = await read_magnit(transport, candidate)
            facts=(checked.metrics.get('magnit_variant') or {}) if checked else {}
            if (not checked or checked.availability != 'confirmed' or canonical_text(checked.brand).strip() != brand
                    or not categories.intersection(facts.get('categories',[]))
                    or not same_variant(candidate, checked) or not matches_selected_deal(candidate.model_dump(),checked.model_dump())
                    or (feedback.for_offer(checked,states) or {}).get('blocks_recommendation')):
                continue
            variants.append({'offer':checked.model_dump(),'same_sku':False,'extra_walking_m':0,
                             'taste':facts.get('taste')})
        return variants
    except (httpx.HTTPError,ValueError,TypeError,KeyError):
        return []


async def x5_branch_variants(transport, original, feedback, states):
    from .background_x5 import BackgroundX5
    from .normalize import amount_from_name, clean, finalize_offer
    from .selected_refresh import read_x5
    from .x5 import conflicting_store, rows

    if (original.sales_channel != 'direct' or not original.store_context_verified or not original.store
            or not re.fullmatch(r'[A-Z0-9]{4}',original.store.id) or not original.amount or original.price_basis!='package'):
        return []
    request = SearchRequest(query=original.name, sources=['pyaterochka'], pyaterochka_store=original.store.id,
                           per_source_limit=12)

    async def find(reader):
        branches = {}
        anchor = await read_x5(reader,original,request,branches)
        if not anchor or not context_equal(original,anchor) or not same_variant(original,anchor):
            return []
        facts = anchor.metrics['x5_variant']
        brand = canonical_text(facts['brand']).strip()
        kind = canonical_text(facts['kind']).strip()
        if not brand or not kind:
            return []
        listing = await reader.get(f'{reader.catalog_base}/catalog/v3/stores/{anchor.store.id}/search',
            q=facts['brand'],mode='store',limit=12,offset=0,include_restrict='true')
        if conflicting_store(listing,anchor.store.id):
            return []
        brand_pattern = re.compile(r'(?<!\w)' + re.escape(brand) + r'(?!\w)')
        candidates = {}
        for row in rows(listing):
            sku = str(row.get('plu') or row.get('id') or '')
            name = clean(row.get('name') or row.get('title'))
            if (not sku.isdecimal() or sku==anchor.id or conflicting_store(row,anchor.store.id)
                    or not brand_pattern.search(canonical_text(name))
                    or amount_from_name(name)!=(anchor.amount,anchor.amount_unit)):
                continue
            candidates.setdefault(sku, name)
            if len(candidates) >= 3:
                break
        variants = []
        for sku,name in candidates.items():
            saved = finalize_offer(Offer(id=sku,source='pyaterochka',name=name,price_rub=anchor.price_rub,
                store=anchor.store,store_context_verified=True,fulfillment='pickup'))
            try:
                checked = await read_x5(reader,saved,request,branches)
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 404:
                    continue
                raise
            if (not checked or not context_equal(anchor,checked)
                    or not same_variant(saved,checked) or checked.availability!='confirmed'):
                continue
            candidate = checked.metrics['x5_variant']
            if (canonical_text(candidate['brand']).strip() != brand
                    or canonical_text(candidate['kind']).strip() != kind
                    or (feedback.for_offer(checked,states) or {}).get('blocks_recommendation')):
                continue
            variants.append({'offer':checked.model_dump(),'same_sku':False,'extra_walking_m':0,
                             'taste':candidate['taste']})
        return variants

    try:
        result = await BackgroundX5(transport).operation(request,find)
        return result if isinstance(result,list) else []
    except (httpx.HTTPError,ValueError,TypeError,KeyError):
        return []


VARIANT_READERS = {'magnit':magnit_branch_variants,'pyaterochka':x5_branch_variants}


async def same_branch_variants(transport, original, feedback, states):
    if reader := VARIANT_READERS.get(original.source):
        return await reader(transport,original,feedback,states)
    return []


async def preflight_variants(transport, plan):
    """Only explicit high priorities, bounded to three items in the chosen route."""
    from .discounts import checkout_prices

    feedback=FieldFeedback(transport.runtime)
    states=feedback.states()
    items=[x for stop in plan['stops'] for x in stop['items']
           if x.get('priority')==3 and ((x['offer']['source'],x['offer']['sales_channel'])
                                      in {('magnit','magnit_in_store'),('pyaterochka','direct')})][:3]

    async def find(item):
        try:
            offers=await asyncio.wait_for(same_branch_variants(
                transport,Offer.model_validate(item['offer']),feedback,states),
                28 if item['offer']['source']=='pyaterochka' else 10)
        except (TimeoutError,RuntimeError):
            return {'id':item['id'],'name':item['offer']['name'],'options':[],'status':'unconfirmed'}
        options=[]
        for variant in offers:
            offer=variant['offer']
            if offer.get('stock') is not None and offer['stock']<item['quantity']:
                continue
            quote=checkout_prices(offer,item['quantity'])
            if quote['total_rub'] is not None:
                options.append({**variant,'purchase_quote':quote})
        return {'id':item['id'],'name':item['offer']['name'],'options':options,
                'status':'options' if options else 'none_confirmed'}

    return await asyncio.gather(*(find(item) for item in items))


async def fallback(engine,data,item_id):
    item=next((x for x in data['items'] if x['id']==item_id),None)
    if not item:raise ValueError('Нет такой позиции')
    original=Offer.model_validate(item['offer'])
    if not original.store:return {'status':'store_required','options':[]}
    if original.source not in {'magnit','pyaterochka','perekrestok','dixy','lenta','krasnoe_beloe'}:return {'status':'not_supported','options':[]}
    from .wishlist import Wishlist
    pool=[x['offer'] for x in data['items']]+[r['current'] or r['original'] for r in Wishlist(engine.transport.runtime).view()['items']]
    route=(data.get('route') or {}).get('plans') or [];stops=route[0]['stops'] if route else []
    route_ids={(s['source'],s['store']['id']) for s in stops};stores={}
    for raw in pool:
        o=Offer.model_validate(raw)
        if o.source==original.source and o.sales_channel==original.sales_channel and o.store_context_verified and o.store and o.store.id!=original.store.id and o.store.distance_m is not None and o.store.distance_m<=3000:
            previous=stores.get(o.store.id)
            if previous is None or o.id==original.id:stores[o.store.id]=o
    ordered=sorted(stores.values(),key=lambda o:((o.source,o.store.id) not in route_ids,o.id!=original.id,o.store.distance_m))[:3]
    candidates=[]
    for representative in ordered:
        candidate=original.model_copy(deep=True);candidate.store=representative.store
        if original.source=='perekrestok' and original.catalog_product_id:
            candidate.id=candidate.store.id+':'+original.catalog_product_id
        if original.source=='magnit':
            from urllib.parse import urlsplit,parse_qs
            st=next(((parse_qs(urlsplit(u).query).get('storetype') or [None])[0] for u in representative.evidence_urls if '/goods/' in u),None)
            st=st or (representative.metrics.get('catalog_read') or {}).get('store_type')
            if not st:continue
            candidate.evidence_urls=[f'https://magnit.ru/webgate/v2/goods/{candidate.id}/stores/{candidate.store.id}?storetype={st}&catalogtype=1']
        candidates.append(candidate)
    feedback=FieldFeedback(engine.transport.runtime);states=feedback.states()
    as_of=datetime.now(timezone.utc);affected=route_store_issues(states,as_of)
    if original.source in VARIANT_READERS:
        try:
            variants=await asyncio.wait_for(same_branch_variants(engine.transport,original,feedback,states),
                                            30 if original.source=='pyaterochka' else 12)
        except (TimeoutError,RuntimeError):
            variants=[]
    else:
        variants=[]
    if not candidates:
        return {'status':'complete' if variants else 'no_known_alternative_stores','options':[],'variants':variants,
                'note':'Среди ранее подтверждённых магазинов этого канала нет другой точки.'}
    result=await refresh(engine,candidates,SearchRequest.model_validate(data['request']),budget_seconds=40)
    options=[]
    from .store_hours import route_access
    for r in result['items']:
        if r['status']!='refreshed' or not r.get('current'):continue
        o=Offer.model_validate(r['current'])
        if o.availability=='unavailable' or o.stock==0 or route_item_issue(o,feedback.for_offer(o,states),affected,as_of):continue
        if route_access(o.source,o.store.model_dump())['status']=='restricted':continue
        options.append({'offer':o.model_dump(),'same_sku':True,'extra_walking_m':None,'extra_walking_seconds':None})
    origin=original.store.model_dump();target=location_for((data.get('route') or {}).get('end_zone') or 'home').model_dump()
    for i,s in enumerate(stops):
        if s['source']==original.source and s['store']['id']==original.store.id and i+1<len(stops):target=stops[i+1]['store'];break
    nodes=[origin,target]+[x['offer']['store'] for x in options]
    if options:
        try:
            async with httpx.AsyncClient(timeout=12) as client:
                r=await client.get(FOOT_ROUTER+'/table/v1/foot/'+';'.join(f"{s['longitude']},{s['latitude']}" for s in nodes),params={'annotations':'distance,duration'})
                r.raise_for_status();response=r.json();matrix=response['distances'];durations=response.get('durations')
            for i,x in enumerate(options,2):
                if all(isinstance(v,(int,float)) for v in [matrix[0][i],matrix[i][1],matrix[0][1]]):x['extra_walking_m']=round(max(0,matrix[0][i]+matrix[i][1]-matrix[0][1]))
                if durations and all(isinstance(v,(int,float)) for v in [durations[0][i],durations[i][1],durations[0][1]]):
                    x['extra_walking_seconds']=round(max(0,durations[0][i]+durations[i][1]-durations[0][1]))
        except (httpx.HTTPError,KeyError,IndexError,TypeError):pass
    options.sort(key=lambda x:(x['extra_walking_m'] is None,x['extra_walking_m'] or 0,x['offer']['price_rub']))
    return {'status':'complete','options':options,'variants':variants,'checked_stores':len(candidates),'checks':[{'status':r['status'],'checked_at':r.get('checked_at'),'store':c.store.model_dump()} for c,r in zip(candidates,result['items'])],
            'note':'Тот же SKU в максимум трёх ранее подтверждённых магазинах. Дополнительный путь от текущего магазина к следующей остановке или домой. Полка не проверена; исходный список не изменён.'}
