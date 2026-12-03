"""K&B's anonymous mobile catalog. Only per-shop disclosed prices become offers."""
import asyncio
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from .budget import BudgetClient, BudgetExceeded

from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

API = 'https://retail-kb.kbapp.ru/api'
WEB_SHOPS = 'https://krasnoeibeloe.ru/api/cities/878/shops/'
CITY = 664  # Mobile city IDs differ from the website's 878.
PAGE_SIZE = 24
MAX_PRODUCTS = 24
MAX_STORES = 64


class CatalogError(Exception):
    """Safe error text, never upstream account or session data."""


def same_shop(row, store, mobile_id):
    lat, lon = number(row.get('latitude')), number(row.get('longitude'))
    return (str(row.get('shop_id')) == str(mobile_id)
            and normalized_address(row.get('name')) == normalized_address(store.address)
            and lat is not None and lon is not None
            and distance(lat, lon, store.latitude, store.longitude) <= 30)


def shop_offer(product, row, store, mobile_id, stamp):
    # City/search prices and "middle" prices are never used as branch prices.
    price = number(row.get('price'))
    if (not same_shop(row, store, mobile_id) or row.get('hidden_price') is True
            or not price or price <= 0 or not product.get('product_id')):
        return None
    amount, unit = amount_from_name(clean(product.get('measure')))
    return finalize_offer(Offer(
        id=store.id+':mobile:'+str(product['product_id']), source='krasnoe_beloe',
        catalog_product_id=str(product['product_id']), name=clean(product.get('name')),
        price_rub=price, amount=amount, amount_unit=unit,
        url='https://krasnoeibeloe.ru/catalog/?q='+quote(clean(product.get('name'))),
        store=store, store_context_verified=True, fulfillment='pickup',
        observed_at=stamp, stock=None, availability='unknown',
        evidence_urls=[API+'/v1/shops/find_by_city/'+str(CITY),
            API+'/v1/products/'+str(product['product_id'])+'/where_buy/'+str(CITY)],
        warnings=['Цена из ответа мобильного каталога для этого филиала. '
            'КБЖУ и физический остаток не подтверждены. Ссылка открывает поиск товара на сайте.']))


class KBMobile:
    def __init__(self, transport):
        self.t = transport
        self.path = transport.runtime / 'kb-mobile-session.json'
        if not hasattr(transport, 'kb_mobile_lock'):
            transport.kb_mobile_lock = asyncio.Lock()

    def save(self, session):
        # Atomic replacement, private from the first byte; no token in logs.
        temp = self.path.with_suffix('.tmp')
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as out:
            json.dump(session, out)
        temp.replace(self.path)

    async def register_guest(self, client, session):
        response = await client.post(API+'/v1/users/registration/', content=b'',
            headers={'Content-Type':'application/x-www-form-urlencoded'})
        if response.status_code != 201:
            raise CatalogError('Гостевая сессия К&Б не открылась (HTTP '+str(response.status_code)+').')
        data = response.json()
        token = (data.get('result') or {}).get('access_token')
        if not data.get('success') or not isinstance(token, str) or not token:
            raise CatalogError('К&Б не выдал гостевую сессию.')
        session['access_token'] = token
        self.save(session)
        client.headers['Authorization'] = 'Bearer '+token

    async def get(self, client, route, **params):
        response = await client.get(API+route, params=params)
        # The mobile service can rotate the anonymous token in a 205 response.
        # A newly registered guest is no substitute for that continuation token.
        if response.status_code in {401, 205} and not self.renewed:
            self.renewed = True
            token = None
            if response.status_code == 205 and response.content:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and payload.get('success') is True:
                    result = payload.get('result')
                    if isinstance(result, dict) and result.get('refreshed_token') is True:
                        token = result.get('access_token')
            if isinstance(token, str) and token and not any(char.isspace() for char in token):
                self.session['access_token'] = token
                self.save(self.session)
                client.headers['Authorization'] = 'Bearer '+token
            else:
                client.headers.pop('Authorization', None)
                await self.register_guest(client, self.session)
            response = await client.get(API+route, params=params)
        if response.status_code != 200:
            raise CatalogError('Мобильный каталог К&Б: HTTP '+str(response.status_code)+'.')
        data = response.json()
        if not isinstance(data, dict) or data.get('success') is not True:
            raise CatalogError('Мобильный каталог К&Б отклонил чтение.')
        return data.get('result')

    @asynccontextmanager
    async def client(self):
        async with self.t.kb_mobile_lock:
            session = json.loads(self.path.read_text()) if self.path.exists() else {}
            self.session, self.renewed = session, False
            if not session.get('user_agent'):
                session['device_id'] = '-'.join(secrets.token_hex(2) for _ in range(4))
                session['user_agent'] = 'RedWhite/3.4.2 (Catalog; Android 35; 1; '+session['device_id']+')'
            headers = {'User-Agent':session['user_agent'], 'Cache-Control':'no-cache', 'Accept':'application/json'}
            if session.get('access_token'):
                headers['Authorization'] = 'Bearer '+session['access_token']
            async with BudgetClient(headers=headers, timeout=15, follow_redirects=False) as client:
                if not session.get('access_token'):
                    await self.register_guest(client, session)
                yield client

    async def search(self, req):
        try:
            async with self.client() as client:
                return await self.read_catalog(client, req)
        except (httpx.HTTPError, ValueError, OSError, CatalogError) as error:
            return SourceResult(source='krasnoe_beloe', status='network_blocked',
                error_code='catalog_access',
                message=str(error) if isinstance(error, CatalogError) else 'Не удалось прочитать мобильный каталог К&Б.',
                browser_evidence={'transport':'mobile_http'}, read_method='api')

    async def reviews(self, product_id, name, amount, unit):
        """Two bounded GETs; no store prices inferred from product-level reviews."""
        if not str(product_id).isdigit():
            return {'status':'variant_not_verified'}
        try:
            async with self.client() as client:
                product = await self.get(client, '/v2/products/'+str(product_id), city_id=CITY)
                if (not isinstance(product, dict) or str(product.get('product_id')) != str(product_id)
                    or clean(product.get('name')).casefold() != clean(name).casefold()
                    or amount is None or amount_from_name(clean(product.get('measure'))) != (amount, unit)):
                    return {'status':'variant_not_verified', 'message':'К&Б не подтвердил точную разновидность и фасовку.'}
                rows = await self.get(client, '/v1/comments/product_comment', product_id=product_id, limit=20, offset=0)
                if not isinstance(rows, list):
                    raise CatalogError('К&Б не вернул список отзывов.')
                return parse_reviews(product, rows)
        except (httpx.HTTPError, ValueError, OSError, CatalogError):
            return {'status':'unavailable', 'message':'К&Б не отдал проверяемые отзывы. Цены поиска сохранены.'}

    async def read_catalog(self, client, req):
        deadline = time.monotonic()+65
        directory = await self.get(client, '/v1/shops/find_by_city/'+str(CITY))
        if not isinstance(directory, dict) or not isinstance(directory.get('shops'), list):
            raise CatalogError('К&Б не вернул список филиалов.')
        # Join the current public directories to retain the website/map IDs.
        web = {}
        try:
            response = await self.t.http.get(WEB_SHOPS, timeout=10)
            if response.status_code == 200 and isinstance(response.json(), list):
                web = {str(r.get('shopNum') or r.get('num')):r for r in response.json()}
        except (httpx.HTTPError, ValueError):
            pass
        stores, branches = {}, {}
        for row in directory['shops']:
            lat, lon = number(row.get('latitude')), number(row.get('longitude'))
            if lat is None or lon is None or not row.get('shop_id') or not row.get('name'):
                continue
            metres = distance(req.location.latitude, req.location.longitude, lat, lon)
            if metres > req.location.radius_m:
                continue
            code = str(row['shop_id']); mapped = web.get(code) or {}
            mapped_lat, mapped_lon = number(mapped.get('lat')), number(mapped.get('lng'))
            verified_map = (mapped.get('id') and normalized_address(mapped.get('address')) == normalized_address(row['name'])
                and mapped_lat is not None and mapped_lon is not None and distance(lat, lon, mapped_lat, mapped_lon) <= 30)
            store = Store(id=str(mapped['id']) if verified_map else 'mobile:'+code, name='Красное & Белое',
                address=clean(row['name']), latitude=lat, longitude=lon, distance_m=metres)
            stores[code] = store
            branches[code] = dict(store_id=store.id, mobile_shop_id=code, address=store.address,
                distance_m=metres, state='not_checked', matched=0, rows=0, hidden_price_count=0,
                missing_price_count=0,
                context_mismatch_count=0, reason='Поиск товаров ещё не выполнен', truncated=True)
        if not stores:
            return SourceResult(source='krasnoe_beloe', status='unsupported_region',
                message='В мобильном справочнике Москвы нет К&Б в указанном радиусе.')
        selected_codes = sorted(stores, key=lambda code: stores[code].distance_m)[:MAX_STORES]
        shop_params = {f'shop_ids[{i}]':code for i, code in enumerate(selected_codes)}
        # City discovery does not establish a store price. Each candidate is
        # resolved through where_buy, whose rows repeat shop IDs and addresses.
        products, offers, unpriced, failures = {}, [], [], []
        search_complete = False
        stop_reason = None
        for offset in (0, PAGE_SIZE):
            try:
                rows = await self.get(client, '/v1/products/search/', type='full', text=req.query,
                    limit=PAGE_SIZE, offset=offset, city_id=CITY)
                if not isinstance(rows, list):
                    raise CatalogError('К&Б не вернул список товаров.')
                for row in rows:
                    if not isinstance(row, dict) or not row.get('product_id') or not row.get('name'):
                        continue
                    if row.get('type') == 'alcohol' and req.query.lower().strip() in {'кола', 'cola'}:
                        continue
                    # Relevance uses name/type/units only here; this dummy price
                    # never becomes an offer or enters ranking.
                    amount, unit = amount_from_name(clean(row.get('measure')))
                    candidate = Offer(id='candidate', source='krasnoe_beloe', name=clean(row['name']),
                        price_rub=1, amount=amount, amount_unit=unit)
                    if relevance(candidate, req):
                        products[str(row['product_id'])] = row
                if len(rows) < PAGE_SIZE:
                    search_complete = True
                    break
                if len(products) >= min(MAX_PRODUCTS, req.per_source_limit):
                    break
            except BudgetExceeded:
                stop_reason = 'request_budget'
                break
            except (CatalogError, httpx.HTTPError, ValueError):
                failures.append('search')
                break
        checked_products = 0
        for code, product in list(products.items())[:min(MAX_PRODUCTS, req.per_source_limit)]:
            if stop_reason:
                break
            if time.monotonic()+4 >= deadline:
                stop_reason = 'time_limit'
                break
            try:
                await asyncio.sleep(.15)
                # The app's native shop_ids filter avoids downloading every Moscow
                # branch for every SKU. Returned IDs/addresses remain independently checked.
                data = await self.get(client, '/v1/products/'+code+'/where_buy/'+str(CITY), **shop_params)
                if (not isinstance(data, dict) or str(data.get('product_id')) != code
                        or clean(data.get('name')) != clean(product['name']) or not isinstance(data.get('shops'), list)):
                    raise CatalogError('К&Б не подтвердил товар в ответе по филиалам.')
                checked_products += 1
                hidden_here = []
                stamp = now()
                for row in data['shops']:
                    mobile_id = str(row.get('shop_id')); store = stores.get(mobile_id)
                    if not store or mobile_id not in selected_codes:
                        continue
                    if not same_shop(row, store, mobile_id):
                        branches[mobile_id]['context_mismatch_count'] += 1
                        continue
                    branch = branches[mobile_id]; branch['rows'] += 1
                    offer = shop_offer(product, row, store, mobile_id, stamp)
                    if offer:
                        offers.append(offer); branch['matched'] += 1
                    else:
                        branch['hidden_price_count' if row.get('hidden_price') is True else 'missing_price_count'] += 1
                        hidden_here.append(store.id)
                if hidden_here:
                    unpriced.append(dict(product_id=code, name=clean(product['name']),
                        measure=clean(product.get('measure')), store_ids=hidden_here,
                        review_reference='mobile:'+code, observed_at=stamp,
                        reason='В ответе этого филиала нет раскрытой числовой цены'))
            except BudgetExceeded:
                stop_reason = 'request_budget'
                break
            except (CatalogError, httpx.HTTPError, ValueError):
                failures.append(code)
                break  # A refusal is not a reason to hammer the next products.
        incomplete = bool(failures or stop_reason)
        for branch in branches.values():
            branch.update(state='offers' if branch['matched'] else 'prices_hidden' if branch['hidden_price_count']
                else 'unavailable' if branch['context_mismatch_count'] or branch['missing_price_count']
                else 'not_checked' if incomplete else 'no_matches',
                reason=stop_reason or ('Часть запросов не выполнена' if failures else None))
            if branch['context_mismatch_count']:
                branch['reason'] = 'Часть ответов не подтвердила адрес и координаты филиала; эти цены исключены'
            if branch['mobile_shop_id'] not in selected_codes:
                branch.update(state='not_checked', reason='За пределами лимита 64 ближайших филиалов за один запрос')
        contexts = sorted(branches.values(), key=lambda b:b['distance_m'])
        priced = sum(b['matched'] > 0 for b in contexts)
        return SourceResult(source='krasnoe_beloe', status='error' if failures and not checked_products else 'partial',
            error_code=stop_reason, offers=offers, stores=sorted(stores.values(), key=lambda s:s.distance_m),
            read_method='api' if checked_products or search_complete else 'access_check', truncated=True,
            browser_evidence={'transport':'mobile_http', 'branches':contexts, 'unpriced_products':unpriced,
                'hidden_price_count':sum(b['hidden_price_count'] for b in contexts), 'failed_products':failures,
                'missing_price_count':sum(b['missing_price_count'] for b in contexts),
                'requested_store_count':len(selected_codes), 'store_limit':MAX_STORES,
                'discovered_products':len(products), 'checked_products':checked_products,
                'discovery_complete':search_complete, 'locator_nearby':len(stores), 'stop_reason':stop_reason,
                'hidden_price_policy_url':'https://krasnoeibeloe.ru/about/backstage/tsena-ogon/'},
            message=f'К&Б: мобильный API, {len(stores)} филиалов в радиусе; точные цены найдены в {priced}. '
                f'Проверено товаров: {checked_products}; поиск ограничен двумя страницами и {MAX_PRODUCTS} карточками. '
                'Скрытые цены не заменяются средними; такие товары перечислены отдельно. '
                'КБЖУ и физический остаток неизвестны.' + (' Часть чтений не завершена.' if incomplete else ''))


def parse_reviews(product, rows):
    rating_data = product.get('rating') or {}
    if not isinstance(rating_data, dict): rating_data = {}
    rating, count = number(rating_data.get('rating')), number(rating_data.get('vote_count'))
    valid = rating is not None and 0 <= rating <= 5 and count is not None and count >= 0 and count.is_integer()
    entries = []
    for row in rows[:20]:
        if not isinstance(row, dict) or not isinstance(row.get('text'), str) or not clean(row['text']): continue
        score = number(row.get('rating'))
        entries.append({'text':clean(row['text'])[:1500],
            'published_at':row.get('date') if isinstance(row.get('date'), str) else None,
            'rating':score if score is not None and 0 <= score <= 5 else None, 'rating_scale':5})
    return {'status':'reviews_observed' if entries else 'rating_observed' if valid else 'no_review_data',
        'source':'krasnoe_beloe', 'product_id':str(product['product_id']), 'product_name':clean(product.get('name')),
        'rating':rating if valid else None, 'rating_scale':5 if valid else None,
        'rating_count':int(count) if valid else None, 'review_count':None,
        'reviews':entries, 'returned_review_count':len(entries), 'reviews_period_complete':False,
        'published_review_dates':sorted({r['published_at'] for r in entries if r['published_at']}),
        'source_url':API+'/v1/comments/product_comment?product_id='+str(product['product_id']),
        'observed_at':now(), 'scope':'verified_product_card', 'store_specific':False,
        'note':'Карточка и фасовка подтверждены; отзывы сети, не филиала. В самих текстовых записях нет артикула, поэтому объединение вариантов сетью не исключено. До 20 текстов; число оценок отдельно от числа отзывов. Часовой пояс дат источник не указал. Качество не выводится из рейтинга.'}
