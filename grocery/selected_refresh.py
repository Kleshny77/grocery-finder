"""Refresh selected identities only; never fall back to an all-store search."""
import asyncio
import re
import time
from math import isfinite
from urllib.parse import urlsplit,parse_qs,urlencode

import httpx
from .models import Offer, SourceResult, SearchRequest, now
from .normalize import clean,number,finalize_offer,distance
from .ranking import normalized_address
from .market import variant_name_tokens
from .shopping import allowed,reference_key
from .kb_mobile import KBMobile,CatalogError,same_shop,store_results
from .background_x5 import BackgroundX5
from .x5 import (ordinary_price,quantity_promotion,native_nutrition,conflicting_store,single_item_sale,
                 package_title,stock_signal,x5_access_failure)
from .background_ozon import BackgroundOzon,selected_address,fresh_page
from .ozon_fresh import BASE as OZON_BASE,parse_product
from .product_links import magnit_product_url, pyaterochka_product_url, live_pyaterochka_url
from .product_media import attach_photo, saved_photo, x5_image_urls
from .catalog_labels import attach_x5_label_origin
from .offer_state import catalog_availability_observation, catalog_order_unavailable, observation
from .magnolia import (Magnolia, category_http_failure, has_saved_pickup_identity, parse_selected_product,
                       product_path, select_pickup, selected_product_path)
from .transport import NetworkBlocked


REFRESH_SOURCES = frozenset({'krasnoe_beloe','pyaterochka','perekrestok','magnit','ozon_fresh','dixy','lenta','magnolia','globus'})


def same_variant(old,new):
    package = (old.amount, old.amount_unit, old.price_basis)
    if package != (new.amount, new.amount_unit, new.price_basis) or old.package_revision != new.package_revision:
        return False
    if old.gtin_verified and new.gtin_verified and old.gtin != new.gtin:
        return False

    left = variant_name_tokens(old.name, package[:2])
    right = variant_name_tokens(new.name, package[:2])
    if left == right:
        return True
    # Magnit's listing and detail can move the brand within the same SKU title.
    return (old.source == new.source == 'magnit' and old.id == new.id
            and len(left) >= 4 and sorted(left) == sorted(right))


def context_equal(old,new):
    if old.source!=new.source or old.sales_channel!=new.sales_channel:return False
    if old.store:
        a,b=old.store,new.store
        return bool(b and a.id==b.id and normalized_address(a.address)==normalized_address(b.address)
            and all(x is not None for x in (a.latitude,a.longitude,b.latitude,b.longitude))
            and distance(a.latitude,a.longitude,b.latitude,b.longitude)<=30 and new.store_context_verified)
    return bool(old.catalog_verified_address and new.catalog_context_verified and
        normalized_address(old.catalog_verified_address)==normalized_address(new.catalog_verified_address))


async def read_kb(reader,client,old):
    if not old.store or not old.catalog_product_id or not old.catalog_product_id.isdigit():return None
    pid=old.catalog_product_id
    # The saved offer's evidence binds product ID; the returned branch is validated again.
    code=old.store.id.removeprefix('mobile:') if old.store.id.startswith('mobile:') else None
    if code is None:
        # Public locator only, one per short client session, never a whole-price sweep.
        if not hasattr(reader,'refresh_directory'):
            d=await reader.get(client,'/v1/shops/find_by_city/664');reader.refresh_directory=d.get('shops',[])
        found=[r for r in reader.refresh_directory if same_shop(r,old.store,str(r.get('shop_id')))]
        if len(found)!=1:return None
        code=str(found[0]['shop_id'])
    product=await reader.get(client,'/v2/products/'+pid,city_id=664,shop_id=code)
    if not isinstance(product,dict) or str(product.get('product_id'))!=pid or not clean(product.get('name')):
        return None
    product = {**product, 'product_id':pid, 'name':clean(product['name']), 'measure':clean(product.get('measure'))}
    data=await reader.get(client,'/v1/products/'+pid+'/where_buy/664',**{'shop_ids[0]':code})
    try:
        (_, offer, _, _), = store_results(data, product, {code:old.store}, now())
    except CatalogError:
        return None
    return offer


def has_saved_x5_identity(offer):
    return (offer.sales_channel=='direct' and offer.store_context_verified and offer.store is not None
            and re.fullmatch(r'[A-Za-z0-9]{4}',offer.store.id) is not None
            and offer.id.isascii() and offer.id.isdecimal() and offer.catalog_product_id in (None,offer.id))


async def read_x5(reader,old,request,stores_by_id=None):
    if not old.store or old.sales_channel!='direct' or not old.id.isascii() or not old.id.isdecimal():return None
    if stores_by_id is None:
        stores_by_id = {}
    if old.store.id not in stores_by_id:
        stores,_=reader.parse_stores(await reader.store_payload(request.model_copy(update={'pyaterochka_store':old.store.id})),request)
        stores_by_id[old.store.id] = next((s for s in stores if s.id==old.store.id),None)
    selected=stores_by_id[old.store.id]
    if selected is None:return None
    endpoint = f'{reader.catalog_base}/catalog/v2/stores/{old.store.id}/products/{old.id}'
    data=await reader.get(endpoint,mode='store',include_restrict='true')
    if not isinstance(data,dict) or conflicting_store(data,old.store.id):return None
    data=data.get('data',data)
    if (not isinstance(data,dict) or str(data.get('plu') or data.get('id'))!=old.id
            or conflicting_store(data,old.store.id)):return None
    if data.get('uom')!='шт':return None
    name=clean(data.get('name') or data.get('title'))
    if not name:return None
    name=package_title(name,data)
    if name is None:return None
    stock, availability = stock_signal(data)
    stock_known = availability!='unknown'
    price = ordinary_price(data.get('prices'))
    if price is None or not isfinite(price) or price<=0:
        price = None
    if price is None and not stock_known:
        return None
    ingredients=clean(data.get('composition') or data.get('ingredients')) or None
    attributes={clean(obj.get('name')).casefold():clean(obj.get('value'))
                for obj in data.get('attributes') or [] if isinstance(obj,dict) and obj.get('name') and obj.get('value')}
    stamp = now()
    offer = finalize_offer(old.model_copy(update={'name':name,
        'url':pyaterochka_product_url(old.id) if old.source == 'pyaterochka' else old.url,
        'live_catalog_url':live_pyaterochka_url(old.id, selected.id) if old.source == 'pyaterochka' else old.live_catalog_url,
        'amount':None,'amount_unit':'unknown','price_rub':price or old.price_rub,
        'price_is_reference_only':not bool(price),
        'regular_price_rub':sale[1] if price and (sale:=single_item_sale(data.get('prices'))) else None,
        'requires_loyalty':False,'applied_min_quantity':None,
        'quantity_promotion':quantity_promotion(data.get('prices')) if price else None,
        'price_valid_until':None,'single_price_rub':None,'single_requires_loyalty':None,
        'store':selected,'store_context_verified':True,'stock':stock,
        'availability':availability,
        'stock_observed_at':stamp if stock_known else None, 'stock_evidence':'x5_store_detail' if stock_known else None,
        'nutrition':native_nutrition(data),'ingredients':ingredients,'ingredients_observed_at':stamp if ingredients else None,
        'brand':attributes.get('бренд') or old.brand,
        'observed_at':stamp if price else old.observed_at,'cache_hit':False,'metrics':{'x5_variant':{
            'brand':attributes.get('бренд'),'kind':attributes.get('тип продукта'),
            'taste':attributes.get('вкус/добавка') or attributes.get('вкус')}}}))
    if same_variant(old,offer):
        offer.catalog_product_id = old.id
        if context_equal(old, offer):
            attach_x5_label_origin(offer, data.get('_published_label_basis'), endpoint, stamp)
        attach_photo(offer,old.id,name,x5_image_urls(data),stamp)
        if 'product_photo' not in offer.metrics and (photo := saved_photo(old)):
            attach_photo(offer,photo['sku'],photo['name'],photo['images'],photo['observed_at'])
            if 'verification' in photo and (binding := offer.metrics.get('product_photo')):
                binding['verification'] = photo['verification']
    return offer


def magnit_store_type(old):
    if not old.store:
        return None
    st=None
    for url in old.evidence_urls:
        p=urlsplit(url)
        if p.hostname=='magnit.ru' and p.path==f'/webgate/v2/goods/{old.id}/stores/{old.store.id}':
            q=parse_qs(p.query);st=(q.get('storetype') or [None])[0]
    if st is None and old.store_context_verified and 'https://magnit.ru/webgate/v2/goods/search' in old.evidence_urls:
        st=(old.metrics.get('catalog_read') or {}).get('store_type')
        product_url = urlsplit(old.url or '')
        query = parse_qs(product_url.query)
        if (st is None and product_url.scheme == 'https' and product_url.netloc == 'magnit.ru'
                and re.fullmatch(r'/product/' + old.id + r'(?:-[^/]+)?/?', product_url.path)
                and query.get('shopCode') == [old.store.id] and query.get('catalogType') == ['1']
                and len(query.get('shopType', [])) == 1):
            st = query['shopType'][0]
    from .providers import Magnit
    return st if st in set(Magnit.OFFLINE_TYPES.values()) else None


async def read_magnit(t,old,*,independent_fields=False):
    if not old.store or old.sales_channel!='magnit_in_store' or old.price_basis not in {'package','kg','liter'} or not old.id.isdigit():return None
    if not (st:=magnit_store_type(old)):return None
    endpoint = f'https://magnit.ru/webgate/v2/goods/{old.id}/stores/{old.store.id}'
    params = {'storetype':st,'catalogtype':'1'}
    data=await t.json(endpoint,params=params)
    if str(data.get('storeCode'))!=old.store.id or str(data.get('id'))!=old.id:return None
    name = clean(data.get('name'))
    if not name and independent_fields:
        return None
    name = name or old.name
    if data.get('pageUrl'):
        q=parse_qs(urlsplit(data['pageUrl']).query)
        if any(q.get(k) not in (None,[v]) for k,v in {'shopCode':old.store.id,'shopType':st,'catalogType':'1'}.items()):return None
    from .providers import extract_nutrition,Magnit,magnit_brand,magnit_regular_price,magnit_multibuy_badge,magnit_stock,magnit_weighted_price,magnit_price_expiry
    from .magnit_promotions import magnit_bundle
    condition = magnit_multibuy_badge(data)
    bundle = magnit_bundle(data) if condition else None
    price_blocked = (condition and not bundle) or (old.store.id,old.id) in Magnit.price_disputes()
    if price_blocked and not independent_fields:
        return None
    is_weighted = bool((data.get('weighted') or {}).get('isWeighted'))
    stock, availability = magnit_stock(data)
    if is_weighted:
        quote = magnit_weighted_price(data)
        if not quote or quote[0] != old.price_basis:
            return None
        price = quote[1]
    else:
        if old.price_basis != 'package':
            return None
        raw_price = number(data.get('price'))
        price = raw_price / 100 if raw_price and raw_price > 0 else None
    if price_blocked:
        price, bundle = None, None
    if not price and availability != 'unavailable' and not (independent_fields and availability == 'confirmed'):
        return None
    regular = magnit_regular_price(data) if price and not is_weighted else None
    ingredients=next((clean(entry.get('value')) for entry in data.get('details',[])
                      if entry.get('type')=='stringType' and clean(entry.get('name')).casefold()=='состав'),None)
    taste=next((clean(attr.get('value')) for entry in data.get('details',[]) if entry.get('type')=='tableType'
                for attr in entry.get('parameters',[]) if clean(attr.get('name')).casefold()=='вкус/добавка'),None)
    categories=[str(code) for code in data.get('categories',[]) if str(code).isdigit()]
    stamp=now()
    offer=finalize_offer(old.model_copy(update={'name':name,'amount':None,'amount_unit':'unknown',
        'brand':magnit_brand(data) or old.brand,
        'url':magnit_product_url(old.id,old.store.id,st,data),
        'price_rub':bundle[0] if bundle else price or old.price_rub,'regular_price_rub':regular,
        'price_is_reference_only':price is None,
        'price_valid_until':magnit_price_expiry(data) if price and not is_weighted and not bundle else None,
        'quantity_promotion':bundle[1] if bundle else None,'applied_min_quantity':None,
        'single_price_rub':None,'single_requires_loyalty':None,
        'requires_loyalty':not bundle and any('карт' in clean(b.get('text')).lower() for b in data.get('badges',[])),
        'nutrition':extract_nutrition(data),'stock':stock,'availability':availability,
        'stock_observed_at':stamp if availability!='unknown' else None,
        'stock_evidence':'magnit_branch_detail' if availability!='unknown' else None,
        'observed_at':stamp if price else old.observed_at,'cache_hit':False,'ingredients':ingredients,'ingredients_observed_at':stamp if ingredients else None,
        'metrics':{'magnit_variant':{'categories':categories,'taste':taste}},
        'evidence_urls':list(dict.fromkeys([endpoint+'?'+urlencode(params), *old.evidence_urls]))}))
    from .product_media import attach_photo,gallery_urls,saved_photo
    if photo:=saved_photo(old):
        attach_photo(offer,photo['sku'],photo['name'],photo['images'],photo['observed_at'])
    attach_photo(offer,data.get('id'),clean(data.get('name')),gallery_urls(data),stamp)
    return offer


class OzonSelected(BackgroundOzon):
    async def read_catalog(self,items):
        found=[]
        for old in items:
            if not old.id.isascii() or not old.id.isdigit():found.append(None);continue
            path='/product/'+old.id+'/?miniapp=supermarket'
            data=await self.page(path)
            address=selected_address(data,old.catalog_verified_address or '')
            if not fresh_page(data,sku=old.id) or not address:found.append(None);continue
            detail=parse_product(data,old.id)
            if not detail:found.append(None);continue
            stamp=now()
            # The exact Fresh card proves this home's catalog, not a warehouse,
            # stock observation or checkout terms inherited from the saved offer.
            current = finalize_offer(old.model_copy(deep=True,update={'name':detail['name'],'amount':None,'amount_unit':'unknown',
                'edible_amount_g':None,'edible_amount_evidence':None,'price_basis':'package',
                'catalog_product_id':old.id,'catalog_context_verified':True,'catalog_verified_address':address,
                'store':None,'store_context_verified':False,'price_context_method':None,
                'url':OZON_BASE+path,'evidence_urls':list(dict.fromkeys([OZON_BASE+path,*old.evidence_urls])),
                'price_rub':detail['price'],'regular_price_rub':detail['regular_price'],'requires_loyalty':detail['requires_loyalty'],
                'bank_price_rub':detail.get('bank_price_rub'),
                'bank_price_condition':'Оплата картой Ozon Банка' if detail.get('bank_price_rub') else None,
                'price_is_reference_only':False,'price_audience':'public','price_condition':None,'price_valid_until':None,
                'nutrition':detail['nutrition'],'ingredients':detail.get('ingredients'),
                'ingredients_observed_at':stamp if detail.get('ingredients') else None,
                'observed_at':stamp,'cache_hit':False,'metrics':{},'quantity_promotion':None,'applied_min_quantity':None,
                'single_price_rub':None,'single_requires_loyalty':None,
                'availability':'unavailable' if detail.get('available') is False else 'unknown',
                'stock':None,'stock_observed_at':None,'stock_evidence':None,'fulfillment':'delivery_candidate',
                'delivery_address_verified':False,'delivery_verified_address':None,'delivery_fee_rub':None,
                'minimum_order_rub':None,'delivery_quote':None,
                'warnings':['Каталог Fresh для выбранного дома. Точный остаток и условия оформления не проверялись.']}))
            if detail['name']:
                attach_photo(current,old.id,detail['name'],detail['images'],stamp)
            found.append(current)
        return found


async def read_lenta(t, old, *, exact_only=False):
    from .lenta import (BASE, EXACT_PRICE_CONTEXT, catalog_params, exact_item_url, parse_product,
                        parse_product_detail, pickup_availability, pickup_availability_metric)
    from .lenta_photos import exact_variant, offer_target

    params = catalog_params(old.store)
    if old.id.isascii() and old.id.isdecimal() and old.store.id.isascii() and old.store.id.isdecimal():
        try:
            detail = await t.json(exact_item_url(old.id), params=params)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status not in {404, 405} or error.response.headers.get('Retry-After'):
                raise
            if exact_only:
                return None, 'product_page_missing' if status == 404 else 'unconfirmed'
        else:
            if isinstance(detail, dict) and detail.get('id') is not None:
                if str(detail['id']) != old.id or str(detail.get('storeId')) != old.store.id:
                    return None, 'context_changed'
                if not isinstance(detail.get('name'),str) or not clean(detail['name']):
                    return None, 'unconfirmed'
                stamp = now()
                if priced := parse_product_detail(detail,old.store,stamp,old.name):
                    return priced,'unconfirmed'
                target = offer_target(old)
                if target and target.identity() and exact_variant(detail,target):
                    if stock := pickup_availability_metric(old,pickup_availability(detail),stamp):
                        return old.model_copy(update={
                            'metrics':old.metrics | {'catalog_availability':stock},
                            'price_is_reference_only':True, 'price_context_method':EXACT_PRICE_CONTEXT,
                            'evidence_urls':[exact_item_url(old.id)+'?'+urlencode(params)],
                            'stock':None, 'stock_observed_at':None, 'stock_evidence':None,
                            'availability':'unknown',
                        }), 'availability_only'
                return None,'unconfirmed'
    if exact_only:
        return None, 'unconfirmed'
    data = await t.json(BASE+'/catalog/v1/items', params={**params, 'query':old.name, 'limit':40, 'offset':0})
    rows = data.get('items') if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None, 'error'
    if any(str(row.get('storeId')) != old.store.id for row in rows):
        return None, 'context_changed'
    matches = [row for row in rows if str(row.get('id')) == old.id]
    if not matches:
        return None, 'sku_not_in_results'
    offer = parse_product(matches[0], old.store, now(), old.name) if len(matches) == 1 else None
    return offer, 'unconfirmed'


from .dixy_native import DixyNative
from .dixy import Dixy, AJAX, product_detail
from .lenta_native import LentaNative,parse_native_product


class DixySelected(DixyNative):
    async def read_catalog(self,items):
        from .dixy import Dixy,SUGGESTIONS,split_store_contexts
        from .dixy_native import product_rows
        from urllib.parse import urlencode
        result=[];selected=None
        req=SearchRequest(query='товар')
        directory=await self.read({'action':'stores'})
        unique,_=split_store_contexts([s for raw in directory.get('items',[]) if (s:=Dixy._store(raw,req))])
        stores={s.id:s for s in unique}
        for old in items:
            store=stores.get(old.store.id) if old.store else None
            if not store or not old.url or old.sales_channel!='dixy_web_store':result.append(None);continue
            article=re.search(r'-((?:tst)?[A-Za-z0-9]{1,24})/?$',urlsplit(old.url).path)
            if not article:result.append(None);continue
            query=article[1]
            if selected!=store.id:await self.read({'action':'select','store_id':store.id});selected=store.id
            raw=product_rows(await self.read({'action':'search','query':query}),query)
            raw=[dict(r,_observed_at=now(),_evidence=SUGGESTIONS+'?'+urlencode({'block':'quickSearch','searchQuery':query})) for r in raw if str(r.get('id'))==old.id]
            offers,_,_=Dixy.parse_offers(store,req.model_copy(update={'query':old.name}),raw,note='Точечная проверка артикула выбранного магазина')
            for o in offers:
                o.sales_channel='dixy_web_store'
                o.price_context_method='native_store_directory_and_product_address'
            result.append(offers[0] if len(offers)==1 else None)
        return result


class LentaSelected(LentaNative):
    def __init__(self,t):super().__init__(t,[])
    async def read_catalog(self,items):
        directory=await self.read({'action':'stores'});results=[];selected=None
        for old in items:
            matches=[r for r in directory.get('items',[]) if old.store and 'PICKUP' in r.get('features',[]) and normalized_address(r.get('addressFull'))==normalized_address(old.store.address)
                     and all(v is not None for v in (old.store.latitude,old.store.longitude,(r.get('coordinates') or {}).get('latitude'),(r.get('coordinates') or {}).get('longitude')))
                     and distance(old.store.latitude,old.store.longitude,r['coordinates']['latitude'],r['coordinates']['longitude'])<=30]
            if len(matches)!=1:results.append((None, 'unconfirmed'));continue
            native=matches[0]
            try:
                if selected != native['id']:
                    selected = None
                    answer = await self.read({'action':'select','store_id':native['id']})
                    if answer.get('storeId') != native['id'] or answer.get('type') != 'pickup':
                        results.append((None, 'context_changed'))
                        continue
                    selected = native['id']
                data = await self.read({'action':'search','query':old.name,'limit':40})
                rows = data.get('items')
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    results.append((None, 'error'))
                    continue
                if any(str(row.get('storeId')).lstrip('0') != str(native.get('alias')).lstrip('0') for row in rows):
                    results.append((None, 'context_changed'))
                    continue
                found = [row for row in rows if str(row.get('id')) == old.id]
                offer = parse_native_product(found[0], old.store, native, now(), old.name) if len(found) == 1 else None
                results.append((offer, 'unconfirmed' if found else 'sku_not_in_results'))
            except NetworkBlocked:
                results.append((None, 'network_blocked'))
        return results


async def refresh_lenta(engine, pairs, results, *, exact_only=False):
    from .lenta import has_saved_exact_pickup_identity
    from .lenta_catalog import record_access_failure

    queue = getattr(engine,'catalog_queue',None)
    if queue is not None and queue.source_retry_after('lenta') > time.time():
        results.update((index,(None,'network_blocked')) for index,_ in pairs)
        return

    missing = []
    for index, old in pairs:
        if (not allowed(old) or not old.store or not old.store_context_verified
                or exact_only and not has_saved_exact_pickup_identity(old)):
            results[index] = (None,'not_supported')
            continue
        native = not exact_only and any(urlsplit(url).netloc == 'lenta.com'
                                       and urlsplit(url).path.startswith('/api-gateway/') for url in old.evidence_urls)
        try:
            result = (None,'unconfirmed') if native else await read_lenta(engine.transport,old,exact_only=exact_only)
        except httpx.HTTPStatusError as error:
            if 'retry_after' in record_access_failure(queue,error):
                for pending,_ in pairs:
                    results.setdefault(pending,(None,'network_blocked'))
                return
            result = (None,'error')
        except NetworkBlocked:
            for pending,_ in pairs:
                results.setdefault(pending,(None,'network_blocked'))
            return
        except (httpx.HTTPError,ValueError):
            result = (None,'error')
        results[index] = result
        if result[0] is None and not exact_only:
            missing.append((index,old))

    if missing:
        rows = await LentaSelected(engine.transport).search([old for _,old in missing])
        if isinstance(rows,list):
            for (index,_),result in zip(missing,rows):
                if result[0] is not None or results[index][1] in {'unconfirmed','error','network_blocked'}:
                    results[index] = result
        elif isinstance(rows,SourceResult):
            for index,_ in missing:
                if results[index][1] in {'unconfirmed','error','network_blocked'}:
                    results[index] = (None,rows.status)


async def read_dixy(transport, old, request):
    url = urlsplit(old.url or '')
    article = re.fullmatch(r'/product/[a-zA-Z0-9_-]+-([a-zA-Z0-9]{1,24})/', url.path)
    if (not old.store or not old.store_context_verified or old.store.latitude is None or old.store.longitude is None
            or url.scheme != 'https' or url.netloc != 'dixy.ru' or not article):
        return None
    if old.sales_channel == 'direct' and AJAX not in old.evidence_urls:
        return None
    store = old.store
    async with Dixy(transport)._client() as client:
        (await client.get('/')).raise_for_status()
        selected = await client.post('/ajax/ajax.php', data={
            'action':'saveStore', 'isDelivery':'false', 'store_id':store.id,
            'coords':f'{store.latitude},{store.longitude}', 'address':store.address,
        })
        selected.raise_for_status()
        response = await client.get(url.path)
        response.raise_for_status()
    if response.url.host != url.hostname or response.url.path != url.path:
        return None
    raw = product_detail(response.text, old.id, article[1])
    if raw is None:
        return None
    raw.update(_observed_at=now(), _evidence=str(response.url))
    offers, _, _ = Dixy.parse_offers(store, request.model_copy(update={'query':old.name}), [raw],
        note='Точечная проверка карточки выбранного филиала Дикси.')
    if len(offers) != 1 or not offers[0].store_context_verified:
        return None
    offer = offers[0]
    # Preserve the saved website observation key for older reports.
    offer.sales_channel = old.sales_channel
    return offer


def _magnolia_access_refused(error):
    return (isinstance(error,httpx.HTTPStatusError)
            and (error.response.status_code in {401,403,429} or 'Retry-After' in error.response.headers))


async def _magnolia_access_response(response):
    if response.status_code in {401,403,429} or 'Retry-After' in response.headers:
        raise httpx.HTTPStatusError('Magnolia refused catalog access',request=response.request,response=response)


async def read_magnolia(transport, pairs, results, *, access_stopped=False, queue=None):
    by_store = {}
    for i, old in pairs:
        if not (allowed(old) and has_saved_pickup_identity(old)):
            results[i] = (None, 'not_supported')
            continue
        by_store.setdefault(old.store.id, []).append((i, old, product_path(old.url)))

    def stop_pending(error=None):
        if error is not None and queue is not None:
            from .catalog_queue import CURSOR_FAILURE_COOLDOWN

            _, evidence = category_http_failure(error,'category_detail_unavailable')
            retry_at = max(time.time()+CURSOR_FAILURE_COOLDOWN,evidence['read_failure'].get('retry_after',0))
            queue.pause_source('magnolia',retry_at)
        for group in by_store.values():
            for i, _, _ in group:
                results.setdefault(i,(None,'network_blocked'))

    if access_stopped or (queue is not None and queue.source_retry_after('magnolia')>time.time()):
        stop_pending()
        return
    reader = Magnolia(transport)
    for group in by_store.values():
        async with reader.client() as client:
            client.event_hooks.setdefault('response',[]).append(_magnolia_access_response)
            try:
                region = await select_pickup(client, group[0][1].store)
            except (httpx.HTTPError, ValueError) as error:
                if _magnolia_access_refused(error):
                    stop_pending(error)
                    return
                for i, _, _ in group:
                    results[i] = (None, 'unconfirmed')
                continue
            for i, old, path in group:
                status = 'unconfirmed'
                try:
                    response = await client.get(path)
                    if (response.status_code == 404 and response.url.host == 'shop.mgnl.ru'
                            and response.url.path == path):
                        current_path = None
                        for query in (old.name,old.catalog_product_id):
                            listing = await client.get('/catalog/',params={'q':query})
                            listing.raise_for_status()
                            if listing.url.host != 'shop.mgnl.ru' or listing.url.path != '/catalog/':
                                raise ValueError('Wrong catalog page')
                            candidate = selected_product_path(listing.text,old.store,old.catalog_product_id,region=region)
                            if candidate and candidate!=path:
                                current_path = candidate
                                break
                        if not current_path or current_path == path:
                            results[i] = (None,'product_page_missing')
                            continue
                        response = await client.get(current_path)
                    response.raise_for_status()
                    if not product_path(str(response.url)):
                        raise ValueError('Wrong product page')
                    canonical_url = str(response.url.copy_with(query=None,fragment=None))
                    offer = parse_selected_product(response.text,old.model_copy(update={'url':canonical_url}),now(),region=region)
                    results[i] = (offer,status)
                except (httpx.HTTPError, ValueError) as error:
                    if _magnolia_access_refused(error):
                        stop_pending(error)
                        return
                    results[i] = (None,status)


async def _refresh_batch(engine,items,request,*,budget_seconds=90,max_items=20,
                         magnolia_access_stopped=False, globus_access_stopped=False, magnit_independent_fields=False,
                         lenta_exact_only=False):
    if not 1<=len(items)<=max_items:raise ValueError('За один раз обновляется от 1 до 20 выбранных позиций.')
    start=asyncio.get_running_loop().time();output=[]
    groups={}
    for i,o in enumerate(items):groups.setdefault(o.source,[]).append((i,o))
    results={}
    lock=engine.search_lock.priority(0) if hasattr(engine.search_lock,'priority') else engine.search_lock
    async with lock:
        for source,pairs in groups.items():
            channels={'dixy':{'direct','dixy_web_store'},'lenta':{'lenta_online_pickup'}}
            rejected=[(i,o) for i,o in pairs if source in channels and o.sales_channel not in channels[source]]
            for i,_ in rejected:results[i]=(None,'not_supported')
            pairs=[(i,o) for i,o in pairs if (i,o) not in rejected]
            if not pairs:continue
            remaining=budget_seconds-(asyncio.get_running_loop().time()-start)
            if remaining<=0:
                for i,_ in pairs:results[i]=(None,'budget_exhausted')
                continue
            if source not in REFRESH_SOURCES:
                for i,_ in pairs:results[i]=(None,'not_supported')
                continue
            async def batch():
                if source=='krasnoe_beloe':
                    reader=KBMobile(engine.transport)
                    async with reader.client() as client:
                        for i,o in pairs:results[i]=(await read_kb(reader,client,o) if allowed(o) else None,'unconfirmed')
                elif source=='pyaterochka':
                    async def operation(reader):
                        stores = {}
                        for i, o in pairs:
                            try:
                                results[i] = (await read_x5(reader, o, request, stores) if allowed(o) else None, 'unconfirmed')
                            except httpx.HTTPStatusError as error:
                                if x5_access_failure(error,'detail') is not None:
                                    raise
                                results[i] = (None, 'unconfirmed' if error.response.status_code == 404 else 'error')
                            except (ValueError, httpx.TransportError):
                                results[i] = (None, 'error')
                    failure = await BackgroundX5(engine.transport).operation(request,operation)
                    if isinstance(failure, SourceResult):
                        for i, _ in pairs:
                            results.setdefault(i, (None, failure.status))
                elif source=='magnolia':
                    await read_magnolia(engine.transport,pairs,results,access_stopped=magnolia_access_stopped,
                                        queue=getattr(engine,'catalog_queue',None))
                elif source=='globus':
                    if globus_access_stopped:
                        results.update((i, (None, 'network_blocked')) for i, _ in pairs)
                    else:
                        from .globus_selected import read_saved
                        await read_saved(engine.transport, request, pairs, results)
                elif source=='perekrestok':
                    from .perekrestok import PEREKRESTOK_ACCESS_PAUSE_SECONDS, Perekrestok
                    from .perekrestok_progress import category_access_pause, save_branch_access_pause

                    queue = getattr(engine,'catalog_queue',None)
                    pending = []
                    for i,offer in pairs:
                        if not allowed(offer):
                            continue
                        if queue and offer.store and category_access_pause(engine,offer.store.id)>time.time():
                            results[i] = (None,'network_blocked')
                        else:
                            pending.append((i,offer))
                    if not pending:
                        return
                    reader = Perekrestok(engine.transport)
                    failure = await reader.with_worker(lambda: reader.read_saved(request,pending,results))
                    if isinstance(failure,SourceResult):
                        branches = {offer.store.id for _,offer in pending if offer.store}
                        if queue and len(branches)==1:
                            save_branch_access_pause(queue,next(iter(branches)),failure.browser_evidence or {},
                                                     time.time()+PEREKRESTOK_ACCESS_PAUSE_SECONDS)
                        for i,_ in pending:
                            results.setdefault(i, (None, failure.status if failure.error_code!='context_unverified' else 'context_changed'))
                elif source=='dixy':
                    fallback = []
                    for i, o in pairs:
                        if not allowed(o):
                            continue
                        try:
                            row = await read_dixy(engine.transport, o, request)
                        except httpx.HTTPStatusError as error:
                            if error.response.status_code != 404 or o.sales_channel != 'dixy_web_store':
                                results[i] = (None, 'error')
                                continue
                            row = None
                        except (httpx.HTTPError, ValueError):
                            results[i] = (None, 'error')
                            continue
                        results[i] = (row, 'unconfirmed')
                        if row is None and o.sales_channel == 'dixy_web_store':
                            fallback.append((i, o))
                    if fallback:
                        rows = await DixySelected(engine.transport).search([o for _, o in fallback])
                        if isinstance(rows, list):
                            for (i, _), row in zip(fallback, rows):
                                results[i] = (row, 'unconfirmed')
                        elif isinstance(rows, SourceResult):
                            for i, _ in fallback:
                                results[i] = (None, rows.status)
                elif source=='ozon_fresh':
                    safe=[(i,o) for i,o in pairs if allowed(o)]
                    if safe:
                        rows=await OzonSelected(engine.transport).search([o for _,o in safe])
                        if isinstance(rows,list):
                            for (i,_),row in zip(safe,rows):results[i]=(row,'unconfirmed')
                elif source=='lenta':
                    await refresh_lenta(engine,pairs,results,exact_only=lenta_exact_only)
                else:
                    from .magnit_backoff import record_publisher_pause

                    queue = getattr(engine,'catalog_queue',None)
                    if queue and queue.source_retry_after('magnit')>time.time():
                        results.update((i,(None,'network_blocked')) for i,_ in pairs)
                        return
                    detail_options = {'independent_fields':True} if magnit_independent_fields else {}
                    for i, o in pairs:
                        try:
                            results[i] = (await read_magnit(engine.transport,o,**detail_options) if allowed(o) else None, 'unconfirmed')
                        except httpx.HTTPStatusError as error:
                            if error.response.status_code in {401,403,407,429,451,503} or error.response.headers.get('Retry-After'):
                                if (runtime := getattr(engine.transport,'runtime',None)) is not None:
                                    record_publisher_pause(runtime,error)
                                for index,_ in pairs:
                                    results.setdefault(index,(None,'network_blocked'))
                                break
                            results[i] = (None, 'unconfirmed' if error.response.status_code == 404 else 'error')
                        except (ValueError, httpx.TransportError):
                            results[i] = (None, 'error')
            try:await asyncio.wait_for(batch(),remaining)
            except asyncio.TimeoutError:
                for i,_ in pairs:results.setdefault(i,(None,'budget_exhausted'))
            except Exception:
                for i,_ in pairs:results.setdefault(i,(None,'error'))
    for i,old in enumerate(items):
        new,status=results.get(i,(None,'unconfirmed'))
        if new:
            if not context_equal(old,new):status='context_changed';new=None
            elif not same_variant(old,new):status='identity_changed';new=None
            else:
                catalog = catalog_availability_observation(new.model_dump())
                if new.source=='lenta' and new.price_is_reference_only and catalog and catalog['fresh']:
                    status = 'availability_only'
                elif new.availability == 'unavailable' or catalog_order_unavailable(catalog):
                    status = 'unavailable'
                elif new.source in {'perekrestok','pyaterochka'} and new.stock_evidence and new.price_is_reference_only:
                    status = 'availability_only'
                else:
                    status = 'refreshed'
        output.append({'reference':reference_key(old),'status':status,'old':old.model_dump(),
            'current':new.model_dump() if new else None,
            'price_change_rub':round(new.price_rub-old.price_rub,2)
                if new and not new.price_is_reference_only and not old.price_is_reference_only else None,
            'terms_changed':bool(new and any(getattr(old,key)!=getattr(new,key)
                for key in ('requires_loyalty','quantity_promotion','weight_promotion'))),
            'checked_at':now(),'read_mode':'selected_product' if status!='not_supported' else 'not_supported',
            'note':('Подтверждено онлайн-наличие в выбранном филиале. Цена не подтверждена.' if status=='availability_only'
                    else 'Проверка выбранной позиции. Физический остаток не гарантирован.')})
    from .catalog_labels import apply_product_labels, supports_product_fields
    positions=[i for i,row in enumerate(output) if row['current']
               and supports_product_fields(row['current']['source'], row['current']['sales_channel'])]
    runtime = getattr(engine.transport,'runtime',None)
    if positions and runtime is not None:
        enriched=apply_product_labels(runtime,
            [Offer.model_validate(output[i]['current']) for i in positions])
        for i,current in zip(positions,enriched,strict=True):
            output[i]['current']=current.model_dump()
    return {'items':output,'budget_seconds':budget_seconds,'elapsed_seconds':round(asyncio.get_running_loop().time()-start,2)}


async def refresh(engine,items,request,*,budget_seconds=90,max_items=50,on_batch=None,magnit_independent_fields=False,
                  lenta_exact_only=False):
    """One bounded refresh, yielding completed batches for durable partial results."""
    if not 1<=len(items)<=max_items:raise ValueError(f'За один раз обновляется от 1 до {max_items} выбранных позиций.')
    from .progress import current_progress
    start=asyncio.get_running_loop().time();output=[]
    stopped = set()
    for offset in range(0,len(items),20):
        remaining=budget_seconds-(asyncio.get_running_loop().time()-start)
        chunk=items[offset:offset+20]
        if remaining<=0:
            rows=[{'reference':reference_key(o),'old':o.model_dump(),'current':None,'status':'budget_exhausted','checked_at':now()} for o in chunk]
        else:
            options = {f'{source}_access_stopped': True for source in stopped}
            rows=(await _refresh_batch(engine,chunk,request,budget_seconds=remaining,
                                       magnit_independent_fields=magnit_independent_fields,
                                       lenta_exact_only=lenta_exact_only,**options))['items']
        stopped.update(r['old']['source'] for r in rows
                       if r['old']['source'] in {'globus', 'magnolia'} and r['status'] == 'network_blocked')
        for r in rows:r['observation']=observation(r['current'] or r['old'],r['status'],r['checked_at'])
        output.extend(rows)
        if on_batch is not None:on_batch(offset,rows)
        good=[Offer.model_validate(r['current']) for r in rows if r.get('current') and r['observation']['price_fresh']]
        for source in {o.source for o in good}:
            result=SourceResult(source=source,status='partial',offers=[o for o in good if o.source==source],message='Точечная проверка выбранного товара')
            if hasattr(engine,'price_history'):engine.price_history.record(request,result)
            if hasattr(engine,'coverage_journal'):engine.coverage_journal.record(request,result)
        progress=current_progress.get()
        if progress is not None:progress.update(phase='refreshing_selected',partial={'items':output.copy()},items_completed=len(output),items_total=len(items))
    return {'status':'complete','items':output,'budget_seconds':budget_seconds,'elapsed_seconds':round(asyncio.get_running_loop().time()-start,2)}
