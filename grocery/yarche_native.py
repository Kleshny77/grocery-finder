"""Native branch promotions with the site's standard 24-row pagination."""
import asyncio
import json
import re
import time

import httpx
from .budget import BudgetClient

from .models import Offer, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

BASE='https://xn--80akiai2b0bl4e.xn--p1ai'
SHOP_ID='2789'
MOSCOW_CITY_ID=550
SHOP_ADDRESS='Город Москва, ул Амурская, д. 2А, к. 2, пом. 4Н'


def category(query):
    q=query.casefold().replace('ё','е')
    for pattern,code in [
        (r'творог|творож|молоко|кефир|йогурт|сметан|ряженк|сливки|масло сливоч','milk'),
        (r'\bкола\b|\bcola\b|напиток|напитки|лимонад|\bвода\b|\bсок\b','napitki'),
        (r'макарон|спагетти|феттуч|вермишель|греч|\bрис\b|крупа|\bмука\b','flour'),
        (r'\bсыр\b|сыры','cheese'),(r'хлеб|хлебцы|батон\b','bread')]:
        if re.search(pattern,q):return code
    return 'alldiscount'


def selected_store(raw, req, expected=None):
    expected = expected or {'id': SHOP_ID, 'address': SHOP_ADDRESS,
        'location': [55.80590755900334, 37.75618670740421]}
    if (str(raw.get('id')) != str(expected['id']) or
            normalized_address(raw.get('address')) != normalized_address(expected['address'])):
        raise ValueError('Selected Yarche branch changed')
    coords=raw.get('location') or []
    if len(coords)!=2:raise ValueError('Missing shop coordinates')
    lat,lon=number(coords[0]),number(coords[1])
    expected_coords = [number(v) for v in expected['location']]
    if lat is None or lon is None or None in expected_coords or distance(lat,lon,*expected_coords)>80:
        raise ValueError('Shop coordinates changed')
    return Store(id=str(raw['id']),name='Ярче!',address=clean(raw['address']),latitude=lat,longitude=lon,
        distance_m=distance(req.location.latitude,req.location.longitude,lat,lon))


def parse_product(row,store,observed,category_code):
    if str(row.get('shop_id'))!=store.id:raise ValueError('Wrong shop in price row')
    product=row.get('product') or {};promotion=row.get('discount_type') or {}
    if not row.get('id') or not product.get('name') or promotion.get('is_Nplus1'):return None
    unit=product.get('unit_code')
    if unit not in {'piece','kg','liter'}:return None
    regular=number(row.get('price'));promo=number(row.get('discount_price'))
    code=promotion.get('code')
    if code not in {None,'percent','shock'}:return None
    price=promo if code in {'percent','shock'} and promo and promo>0 else regular
    if price is None or price<=0:return None
    return finalize_offer(Offer(id=str(row['id']),source='yarche',sales_channel='direct',name=clean(product['name']),
        price_rub=price,regular_price_rub=regular if regular and regular>price else None,
        price_basis={'piece':'package','kg':'kg','liter':'liter'}[unit],store=store,store_context_verified=True,
        fulfillment='pickup',availability='unknown',stock=None,observed_at=observed,
        url=BASE+'/moskva/',
        evidence_urls=[BASE+'/get_shop/',BASE+f'/get_discounts/{category_code}/day/{store.id}/0/24/'],
        warnings=['Текущая акция официального сайта выбранного филиала. Цена на полке может отличаться; КБЖУ и физический остаток неизвестны.']))


class YarcheNative:
    def __init__(self,transport):
        self.t=transport
        self.lock=transport.locks.setdefault('yarche_native',asyncio.Lock())

    async def search(self,req):
        async with self.lock:
            runtime=self.t.runtime;session=runtime/'yarche-session.json';failed=runtime/'yarche-native-block.json'
            setup=runtime/'yarche-setup-result.json'
            if not session.exists():return SourceResult(source='yarche',status='disabled',message='Прямой доступ Ярче ещё не настроен.')
            if failed.exists() and failed.stat().st_mtime>time.time()-900 and (not setup.exists() or setup.stat().st_mtime<failed.stat().st_mtime):
                return SourceResult(source='yarche',status='network_blocked',read_method='access_check',message='Прямой сайт Ярче требует повторную капчу.')
            jar=httpx.Cookies()
            for c in json.loads(session.read_text()):jar.set(c['name'],c['value'],domain=c['domain'],path=c['path'])
            async with BudgetClient(base_url=BASE,cookies=jar,timeout=15,follow_redirects=True,
                headers={'Accept':'application/json','Referer':BASE+'/moskva/','User-Agent':'Mozilla/5.0'}) as client:
                async def read(path):
                    response=await client.get(path);response.raise_for_status();data=response.json()
                    if isinstance(data,dict) and data.get('captcha_required'):
                        failed.write_text('{}');failed.chmod(0o600)
                        raise PermissionError('captcha')
                    return data
                try:
                    initial = await read('/get_shop/')
                    if initial == '':
                        # A valid session can have no pinned shop. Use the public
                        # Moscow directory and verify city identity in its rows.
                        city_id = MOSCOW_CITY_ID
                    elif isinstance(initial, dict) and isinstance(initial.get('city'), dict):
                        city = initial['city']
                        city_id = city.get('id') if city.get('name') == 'Москва' else None
                    else:
                        city_id = None
                    if type(city_id) is not int:
                        raise ValueError('Unknown city in store locator')
                    listed = await read(f'/get_shops/{city_id}')
                    if not isinstance(listed, list):raise ValueError('Missing native shop list')
                    city_verified = False
                    nearby = []
                    for raw in listed:
                        city = raw.get('city') if isinstance(raw, dict) else None
                        if not isinstance(city, dict) or city.get('id') != city_id or city.get('name') != 'Москва':
                            continue
                        city_verified = True
                        candidate = selected_store(raw, req, raw)
                        if candidate.distance_m <= req.location.radius_m:nearby.append((candidate,raw))
                    if not city_verified:
                        raise ValueError('Moscow directory context not confirmed')
                    nearby.sort(key=lambda pair: pair[0].distance_m)
                    if not nearby:return SourceResult(source='yarche',status='unsupported_region',
                        message='В актуальном официальном списке Ярче нет магазинов в заданном радиусе.')
                    all_offers=[];branches=[];stores=[];truncated=False;started=time.monotonic()
                    for candidate, raw in nearby:
                        if time.monotonic()-started>80:
                            branches.append({'store_id':candidate.id,'address':candidate.address,'distance_m':candidate.distance_m,'state':'not_checked','reason':'Ограничение времени одного поиска'})
                            truncated=True;continue
                        # This selects a branch in an isolated HTTP session, never in the user's browser.
                        try:
                            # Native catalog carries shop_id in every row. The fresh official
                            # locator supplies the address; no browser preference is changed.
                            store=candidate
                            code=category(req.query);offers={};seen=set();offset=0;total=None;pages=0
                            while pages<42 and time.monotonic()-started<80:
                                data=await read(f'/get_discounts/{code}/day/{store.id}/{offset}/24/')
                                rows=data.get('discounts');count=data.get('total_count')
                                if not isinstance(rows,list) or not isinstance(count,int) or count<0:raise ValueError('Unknown native response')
                                total=count;pages+=1;observed=now()
                                for row in rows:
                                    offer=parse_product(row,store,observed,code)
                                    if row.get('id') in seen:continue
                                    seen.add(row.get('id'))
                                    if offer and relevance(offer,req):
                                        offer.id=store.id+':'+offer.id
                                        offers[offer.id]=offer
                                offset+=len(rows)
                                if not rows or offset>=total or len(offers)>=req.per_source_limit:break
                                await asyncio.sleep(.3)

                            found=list(offers.values())[:req.per_source_limit]
                            all_offers.extend(found);stores.append(store)
                            limited=offset<(total or 0) or len(offers)>len(found);truncated |= limited
                            branches.append({'store_id':store.id,'address':store.address,'distance_m':store.distance_m,
                                'state':'offers' if found else 'no_matches','offers_count':len(found),
                                'category_total':total,'rows_read':offset,'truncated':limited})
                        except PermissionError:
                            raise
                        except (httpx.HTTPError,ValueError,TypeError,KeyError):
                            branches.append({'store_id':candidate.id,'address':candidate.address,'distance_m':candidate.distance_m,
                                'state':'unavailable','reason':'Филиал или его цены не подтверждены'})
                            truncated=True
                    failed.unlink(missing_ok=True)
                    return SourceResult(source='yarche',status='partial',offers=all_offers,stores=stores,
                        truncated=truncated,browser_evidence={'catalog_channel':'direct','scope':'published_promotions',
                            'locator':f'/get_shops/{city_id}','discovered_branches':len(nearby),'branches':branches},
                        message=f'Прямые акции Ярче: прочитано {len(stores)} из {len(nearby)} филиалов в радиусе. '
                            'Список магазинов получен заново с официального сайта, каждая цена проверена по shop_id. '
                            'Это акции, не весь ассортимент. КБЖУ и физический остаток неизвестны.')
                except PermissionError:
                    return SourceResult(source='yarche',status='network_blocked',read_method='access_check',message='Прямой сайт Ярче требует повторную капчу.')
                except (httpx.HTTPError,ValueError,TypeError,KeyError):
                    return SourceResult(source='yarche',status='error',read_method='access_check',message='Прямой каталог Ярче не удалось подтвердить; непроверенные цены исключены.')
