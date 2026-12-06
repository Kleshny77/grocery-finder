"""K&B's anonymous mobile catalog. Only per-shop disclosed prices become offers."""
import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from collections import Counter, defaultdict
from email.utils import parsedate_to_datetime
from datetime import datetime
from urllib.parse import quote

import httpx
from .budget import BudgetClient, BudgetExceeded, source_deadline
from .catalog_progress import observation_day
from .kb_availability import published_availability

from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .product_media import attach_photo, image_url
from .ranking import normalized_address, relevance

API = 'https://retail-kb.kbapp.ru/api'
WEB_SHOPS = 'https://krasnoeibeloe.ru/api/cities/878/shops/'
CITY = 664  # Mobile city IDs differ from the website's 878.
PAGE_SIZE = 24
MAX_PRODUCTS = 24
MAX_STORES = 64
CONTINUATION_BATCH = 6
RATE_LIMIT_BACKOFF = 900
CURSOR_SCOPE = 'city_search_then_mobile_store_prices'
CATEGORY_SCOPE = 'city_category_then_mobile_store_prices'
CATEGORY_INTERRUPTION_STOPS = frozenset({'request_budget','time_limit','rate_limited'})
# First-party Moscow menu, checked independently of keyword results. Mixed
# alcohol/cocktail collections and non-food sections are outside this reader.
FOOD_CATEGORIES = {
    100095: 'Вода, соки, напитки', 100099: 'Готовая еда',
    101101: 'Спортпит, полезный перекус', 101025: 'Мясо, рыба, икра',
    100004: 'Заморозка, мороженое', 101078: 'Молоко, сыры, яйцо',
    100006: 'Чай, кофе', 101014: 'Бакалея, консервы',
    101024: 'Фрукты, овощи', 100101: 'Шоколад, конфеты',
    101043: 'Хлеб, печенье', 101060: 'Снеки',
}


class CatalogError(Exception):
    """Safe error text, never upstream account or session data."""

    def __init__(self, message, code='mobile_catalog_unverified', *, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def food_category_selection(query):
    words = clean(query).casefold().split(maxsplit=1)
    if not words or words[0] != 'категория':
        return None
    name = words[1] if len(words) == 2 else ''
    matches = [(ident, title) for ident, title in FOOD_CATEGORIES.items()
               if name == str(ident) or name == title.casefold()]
    if len(matches) != 1:
        raise CatalogError('К&Б: укажите точное название или ID проверенной продовольственной категории.',
                           'category_context_unverified')
    return matches[0]


def category_product_candidate(row):
    if not isinstance(row, dict) or row.get('type') != 'product':
        return None
    ident = row.get('product_id')
    code = str(ident) if type(ident) in (str, int) else ''
    name = clean(row.get('name'))
    if not code.isascii() or not code.isdecimal() or int(code) <= 0 or not name:
        return None
    return product_metadata(row, code, name, clean(row.get('measure')))


def product_metadata(row, code, name, measure):
    product = {'product_id': code, 'name': name, 'measure': measure}
    if photo := image_url('krasnoe_beloe', row.get('img')):
        product.update(img=photo, photo_observed_at=now())
    return product


def usable_category_manifest(category):
    return isinstance(category,dict) and (
        category.get('complete') is True and category.get('head_verified') is True
        or category.get('stop_reason') in CATEGORY_INTERRUPTION_STOPS)


def retry_at(header, stamp):
    if header:
        try:
            suggested = stamp+int(header) if header.isdecimal() else parsedate_to_datetime(header).timestamp()
            return max(stamp+RATE_LIMIT_BACKOFF,suggested)
        except (OverflowError, OSError, TypeError, ValueError):
            pass
    return stamp+RATE_LIMIT_BACKOFF


def scope_key(targets):
    identity = [(code, store.id, normalized_address(store.address), round(store.latitude,4), round(store.longitude,4))
                for code, store in sorted(targets.items())]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]


def product_candidate(row, req):
    if not isinstance(row, dict):
        return None
    code = str(row.get('product_id') or '')
    name = clean(row.get('name'))
    if not code.isascii() or not code.isdecimal() or not name:
        return None
    if row.get('type') == 'alcohol' and req.query.lower().strip() in {'кола', 'cola'}:
        return None
    measure = clean(row.get('measure'))
    amount, unit = amount_from_name(measure)
    candidate = Offer(id=code, source='krasnoe_beloe', name=name, price_rub=1, amount=amount, amount_unit=unit)
    if relevance(candidate, req):
        return product_metadata(row, code, name, measure)


def check_product_lookup(data, product):
    if (not isinstance(data, dict) or str(data.get('product_id')) != product['product_id']
            or clean(data.get('name')) != product['name'] or not isinstance(data.get('shops'), list)):
        raise CatalogError('К&Б не подтвердил товар в ответе по филиалам.', 'product_context_unverified')
    listed_amount, listed_unit = amount_from_name(product['measure'])
    current_amount, current_unit = amount_from_name(clean(data.get('measure')))
    if (listed_amount and current_amount
            and (listed_amount, listed_unit) != (current_amount, current_unit)):
        raise CatalogError('К&Б вернул другую фасовку.', 'product_context_unverified')
    if any(not isinstance(row, dict) or not row.get('shop_id') for row in data['shops']):
        raise CatalogError('Список ответов филиалов повреждён.', 'lookup_shape_unverified')


def store_results(data, product, targets, stamp):
    check_product_lookup(data, product)
    rows_by_code = defaultdict(list)
    for row in data['shops']:
        code = str(row['shop_id'])
        if code in targets:
            rows_by_code[code].append(row)
    observations = []
    for code, store in targets.items():
        rows = rows_by_code[code]
        offer = card = None
        if not rows:
            gap = 'shop_not_returned'
        elif len(rows) != 1:
            gap = 'ambiguous_shop_rows'
        elif not same_shop(rows[0], store, code):
            gap = 'shop_context_unverified'
        else:
            row = rows[0]
            card = published_availability(row, product, store, code, stamp)
            if row.get('hidden_price') is True:
                gap = 'hidden_price'
            else:
                offer = shop_offer(product, row, store, code, stamp)
                gap = None if offer else 'price_missing'
            if offer is not None and card is not None:
                offer.metrics['catalog_availability'] = card
        observations.append((code, offer, gap, card))
    return observations


def same_shop(row, store, mobile_id):
    lat, lon = number(row.get('latitude')), number(row.get('longitude'))
    return (str(row.get('shop_id')) == str(mobile_id)
            and normalized_address(row.get('name')) == normalized_address(store.address)
            and lat is not None and lon is not None
            and distance(lat, lon, store.latitude, store.longitude) <= 30)


def select_exact_target(req, directory, web):
    """Resolve the saved store before any product search or branch price lookup."""
    location = req.location
    expected = Store(id=req.kb_store_id, name='Красное & Белое', address=location.address,
                     latitude=location.latitude, longitude=location.longitude, distance_m=0)
    address = normalized_address(expected.address)
    web_point = None
    if not address:
        raise CatalogError('К&Б: для точной проверки нужен сохранённый адрес филиала.', 'shop_context_unverified')
    if expected.id.startswith('mobile:'):
        code = expected.id.removeprefix('mobile:')
    else:
        mapped = [row for row in web if str(row.get('id')) == expected.id]
        if not mapped:
            if (any(normalized_address(row.get('address')) == address for row in web)
                    or any(normalized_address(row.get('name')) == address for row in directory)):
                raise CatalogError('К&Б: адрес есть в справочнике с другой привязкой.', 'shop_context_unverified')
            raise CatalogError('К&Б: сохранённый ID и адрес отсутствуют в текущих справочниках.', 'shop_not_listed')
        if len(mapped) != 1:
            raise CatalogError('К&Б: сохранённый ID повторяется в веб-справочнике.', 'shop_context_unverified')
        row = mapped[0]
        code = str(row.get('shopNum') or row.get('num') or '')
        web_point = number(row.get('lat')), number(row.get('lng'))
        if (not code or normalized_address(row.get('address')) != address or None in web_point
                or distance(*web_point, expected.latitude, expected.longitude) > 30
                or sum(str(item.get('shopNum') or item.get('num')) == code for item in web) != 1):
            raise CatalogError('К&Б: веб-справочник не подтвердил адрес или координаты филиала.', 'shop_context_unverified')

    matches = [row for row in directory if str(row.get('shop_id')) == code]
    if not matches and expected.id.startswith('mobile:') and not any(
        normalized_address(row.get('name')) == address for row in directory
    ):
        raise CatalogError('К&Б: сохранённый код и адрес отсутствуют в мобильном справочнике.', 'shop_not_listed')
    if len(matches) != 1 or not same_shop(matches[0], expected, code):
        raise CatalogError('К&Б: мобильный справочник не подтвердил сохранённую привязку.', 'shop_context_unverified')
    mobile = matches[0]
    lat, lon = number(mobile['latitude']), number(mobile['longitude'])
    if web_point is not None and distance(*web_point, lat, lon) > 30:
        raise CatalogError('К&Б: координаты сайта и мобильного справочника расходятся.', 'shop_context_unverified')
    store = expected.model_copy(update={'address': clean(mobile['name']), 'latitude': lat, 'longitude': lon,
                                       'distance_m': distance(location.latitude, location.longitude, lat, lon)})
    return {code: store}


def shop_offer(product, row, store, mobile_id, stamp):
    # City/search prices and "middle" prices are never used as branch prices.
    raw = row.get('price')
    if not (type(raw) in (int,float) or isinstance(raw,str) and re.fullmatch(r'\d+(?:[.,]\d+)?',raw.strip())):
        return None
    price = number(raw)
    if (not same_shop(row, store, mobile_id) or row.get('hidden_price') is True
            or not price or not math.isfinite(price) or price <= 0 or not product.get('product_id')):
        return None
    amount, unit = amount_from_name(clean(product.get('measure')))
    offer = finalize_offer(Offer(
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
    attach_photo(offer, product['product_id'], offer.name, [product.get('img')],
                 product.get('photo_observed_at', stamp), package_measure=product.get('measure'))
    return offer


class KBMobile:
    def __init__(self, transport):
        self.t = transport
        self.path = transport.runtime / 'kb-mobile-session.json'
        self.continuation_scope = None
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
        self.check_rate_limit(response, session)
        if response.status_code != 201:
            raise CatalogError('Гостевая сессия К&Б не открылась (HTTP '+str(response.status_code)+').')
        data = response.json()
        token = (data.get('result') or {}).get('access_token')
        if not data.get('success') or not isinstance(token, str) or not token:
            raise CatalogError('К&Б не выдал гостевую сессию.')
        session['access_token'] = token
        self.save(session)
        client.headers['Authorization'] = 'Bearer '+token

    def check_rate_limit(self, response, session):
        if response.status_code == 429:
            until = retry_at(response.headers.get('Retry-After'),time.time())
            session['retry_after'] = until
            self.save(session)
            raise CatalogError('К&Б ограничил частоту запросов.', 'rate_limited', retry_after=until)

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
        self.check_rate_limit(response, self.session)
        if response.status_code != 200:
            code = {401:'needs_login',403:'http_forbidden'}.get(response.status_code,'mobile_catalog_unverified')
            raise CatalogError('Мобильный каталог К&Б: HTTP '+str(response.status_code)+'.', code)
        data = response.json()
        if not isinstance(data, dict) or data.get('success') is not True:
            raise CatalogError('Мобильный каталог К&Б отклонил чтение.')
        return data.get('result')

    @asynccontextmanager
    async def client(self):
        async with self.t.kb_mobile_lock:
            session = json.loads(self.path.read_text()) if self.path.exists() else {}
            if (until := session.get('retry_after',0)) > time.time():
                raise CatalogError('К&Б ограничил частоту запросов. Повтор отложен.', 'rate_limited', retry_after=until)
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
                error_code=error.code if isinstance(error,CatalogError) else 'catalog_access',
                message=str(error) if isinstance(error, CatalogError) else 'Не удалось прочитать мобильный каталог К&Б.',
                browser_evidence={'transport':'mobile_http','retry_after':getattr(error,'retry_after',None)}, read_method='api')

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

    async def directory(self, client):
        directory = await self.get(client, '/v1/shops/find_by_city/'+str(CITY))
        if (not isinstance(directory, dict) or not isinstance(directory.get('shops'), list)
                or not all(isinstance(row, dict) for row in directory['shops'])):
            raise CatalogError('К&Б не вернул список филиалов.', 'shop_directory_unverified')
        return directory['shops']

    async def local_targets(self, client, req):
        directory = await self.directory(client)
        web = {}
        try:
            response = await self.t.http.get(WEB_SHOPS, timeout=10)
            if response.status_code == 200 and isinstance(response.json(), list):
                web = {str(r.get('shopNum') or r.get('num')):r for r in response.json() if isinstance(r,dict)}
        except (httpx.HTTPError, ValueError, BudgetExceeded):
            pass
        stores = {}
        for row in directory:
            lat, lon = number(row.get('latitude')), number(row.get('longitude'))
            if lat is None or lon is None or not row.get('shop_id') or not row.get('name'):
                continue
            metres = distance(req.location.latitude, req.location.longitude, lat, lon)
            if metres > req.location.radius_m:
                continue
            code = str(row['shop_id'])
            mapped = web.get(code) or {}
            mapped_lat, mapped_lon = number(mapped.get('lat')), number(mapped.get('lng'))
            verified_map = (mapped.get('id') and normalized_address(mapped.get('address')) == normalized_address(row['name'])
                and mapped_lat is not None and mapped_lon is not None and distance(lat, lon, mapped_lat, mapped_lon) <= 30)
            store = Store(id=str(mapped['id']) if verified_map else 'mobile:'+code, name='Красное & Белое',
                address=clean(row['name']), latitude=lat, longitude=lon, distance_m=metres)
            if code in stores:
                raise CatalogError('Справочник К&Б вернул один код для нескольких строк.', 'shop_directory_unverified')
            stores[code] = store
        if len({s.id for s in stores.values()}) != len(stores):
            raise CatalogError('В двух строках К&Б совпал код магазина.', 'shop_directory_unverified')
        return dict(sorted(stores.items(), key=lambda entry: (entry[1].distance_m,entry[0])))

    async def exact_target(self, client, req):
        directory = await self.directory(client)
        if not directory or not any(row.get('shop_id') and row.get('name') for row in directory):
            raise CatalogError('К&Б: мобильный справочник не вернул записи филиалов.', 'shop_directory_unverified')
        web = None
        if not req.kb_store_id.startswith('mobile:'):
            response = await self.t.http.get(WEB_SHOPS, timeout=10)
            if response.status_code == 429:
                self.check_rate_limit(response, self.session)
            response.raise_for_status()
            web = response.json()
            if (not isinstance(web, list) or not web or not all(isinstance(row, dict) for row in web)
                    or not any(row.get('id') and row.get('address') for row in web)):
                raise CatalogError('К&Б: веб-справочник не вернул записи филиалов.', 'shop_directory_unverified')
        return select_exact_target(req, directory, web)

    async def discover(self, client, req):
        products, seen = [], set()
        for offset in (0, PAGE_SIZE):
            try:
                rows = await self.get(client, '/v1/products/search/', type='full', text=req.query,
                    limit=PAGE_SIZE, offset=offset, city_id=CITY)
                if (not isinstance(rows, list) or len(rows) > PAGE_SIZE
                        or not all(isinstance(row,dict) and row.get('product_id') for row in rows)):
                    raise CatalogError('К&Б не вернул полный формат поискового окна.', 'discovery_unverified')
                ids = {str(row['product_id']) for row in rows}
                if len(ids) != len(rows) or ids & seen:
                    return products, False, 'overlapping_discovery_pages'
                seen.update(ids)
                products.extend(candidate for row in rows if (candidate := product_candidate(row,req)))
                if len(rows) < PAGE_SIZE:
                    return products, True, None
                if len(products) >= MAX_PRODUCTS:
                    break
            except BudgetExceeded:
                return products, False, 'request_budget'
            except (CatalogError, httpx.HTTPError, ValueError) as error:
                return products, False, error.code if isinstance(error,CatalogError) else 'discovery_unverified'
        return products, False, None

    async def discover_category(self, client, selection):
        ident, title = selection
        products, seen, first_ids = [], set(), None
        day = observation_day(time.time())
        deadline = getattr(self, 'category_deadline', time.monotonic() + 65)
        category = dict(category_id=ident, title=title, city_id=CITY, total=None, ids=[],
                        pages_read=0, complete=False, head_verified=False, observed_at=now())

        def check_day():
            if observation_day(time.time()) != day:
                raise CatalogError('К&Б: сменился день московского каталога.', 'day_changed')

        def before_read():
            check_day()
            if time.monotonic() >= deadline:
                raise CatalogError('К&Б: истёк срок чтения категории.', 'time_limit')

        async def page(offset):
            before_read()
            if category['pages_read']:
                await asyncio.sleep(.15)
                before_read()
            data = await self.get(client, '/v1/products/', city_id=CITY, category_id=ident,
                                  limit=PAGE_SIZE, offset=offset)
            check_day()
            if (not isinstance(data, dict) or type(data.get('count')) is not int or data['count'] < 0
                    or not isinstance(data.get('products'), list) or len(data['products']) > PAGE_SIZE):
                raise CatalogError('К&Б не подтвердил структуру страницы категории.', 'category_page_unverified')
            candidates = [category_product_candidate(row) for row in data['products']]
            if any(candidate is None for candidate in candidates):
                raise CatalogError('К&Б не подтвердил товары продовольственной категории.', 'category_page_unverified')
            keys = [candidate['product_id'] for candidate in candidates]
            if len(keys) != len(set(keys)):
                raise CatalogError('К&Б повторил артикул на странице категории.', 'overlapping_category_pages')
            return candidates, keys, data['count']

        reason = None
        try:
            before_read()
            menu = await self.get(client, '/v1/products/categories/', city_id=CITY)
            check_day()
            rows = menu.get('categories') if isinstance(menu, dict) else None
            if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)):
                raise CatalogError('К&Б не подтвердил меню категорий.', 'category_context_unverified')
            selected = [row for row in rows if row.get('category_id') == ident]
            named = [row for row in rows if clean(row.get('name')).casefold() == title.casefold()]
            if (len(selected) != 1 or len(named) != 1 or named[0] is not selected[0]
                    or type(selected[0].get('category_id')) is not int
                    or type(selected[0].get('parent_id')) is not int or selected[0]['parent_id'] != 0):
                raise CatalogError('К&Б не подтвердил выбранную продовольственную категорию.', 'category_context_unverified')
            while True:
                candidates, keys, total = await page(len(products))
                if category['total'] is not None and total != category['total']:
                    raise CatalogError('К&Б изменил счётчик категории.', 'category_count_changed')
                if seen.intersection(keys):
                    raise CatalogError('К&Б повторил артикулы между страницами категории.', 'overlapping_category_pages')
                if len(products) + len(keys) > total:
                    raise CatalogError('К&Б вернул больше товаров, чем заявлено.', 'category_page_unverified')
                category['total'] = total
                if first_ids is None:
                    first_ids = keys
                products.extend(candidates)
                seen.update(keys)
                category['ids'].extend(keys)
                category.update(pages_read=category['pages_read'] + 1, observed_at=now())
                if len(products) == total:
                    _, head, head_total = await page(0)
                    if head_total != total:
                        raise CatalogError('К&Б изменил счётчик при повторной сверке начала.', 'category_count_changed')
                    if head != first_ids:
                        raise CatalogError('К&Б изменил порядок начала категории.', 'category_head_changed')
                    category.update(complete=True, head_verified=True, observed_at=now())
                    break
                if len(keys) < PAGE_SIZE:
                    raise CatalogError('К&Б вернул короткую страницу до конца категории.', 'short_category_page')
        except BudgetExceeded:
            reason = 'request_budget'
        except (CatalogError, httpx.HTTPError, ValueError) as error:
            reason = error.code if isinstance(error, CatalogError) else 'category_read_failed'
        if reason:
            category['stop_reason'] = reason
        return products, category['complete'], reason, category

    @staticmethod
    def manifest(req, targets, products, discovery_complete, city_category=None):
        selection = [sorted(set(req.exclude)), sorted(set(req.match_queries))]
        selection_key = hashlib.sha256(json.dumps(selection,ensure_ascii=False).encode()).hexdigest()[:16]
        state = {'source':'krasnoe_beloe','sales_channel':'direct','scope':CATEGORY_SCOPE if city_category else CURSOR_SCOPE,'query':req.query,
                'kb_scope_key':scope_key(targets),'kb_manifest_day':observation_day(time.time()),
                'kb_selection_key':selection_key,
                'kb_targets':{code:store.model_dump() for code,store in targets.items()},
                'kb_products':products, 'discovery_complete':discovery_complete,
                'total_index_hits':len(products),'offset':0,'next_offset':0}
        if city_category is not None:
            state['kb_city_category'] = city_category
            state['kb_manifest_day'] = observation_day(datetime.fromisoformat(city_category['observed_at']).timestamp())
        return state

    async def lookup_batch(self, client, req, state, stores, batch_limit, discovery_stop=None):
        deadline = time.monotonic()+65
        category = state.get('kb_city_category') if state.get('scope') == CATEGORY_SCOPE else None
        if category is not None:
            deadline = min(deadline, getattr(self, 'category_deadline', float('inf')),
                           source_deadline.get() or float('inf'))
        targets = {code:stores[code] for code in state['kb_targets']}
        shop_params = {f'shop_ids[{i}]':code for i,code in enumerate(targets)}
        start = state['next_offset']
        products = state['kb_products']
        outcomes = {code:{} for code in targets}
        cards = {code:{} for code in targets}
        processed, offers, unpriced = [], [], []
        stop_reason = discovery_stop
        failure = None
        for product in products[start:start+batch_limit]:
            if stop_reason:
                break
            if category is not None and state['kb_manifest_day'] != observation_day(time.time()):
                stop_reason = 'day_changed'
                break
            if time.monotonic()+4 >= deadline:
                stop_reason = 'time_limit'
                break
            code = product['product_id']
            try:
                await asyncio.sleep(.15)
                data = await self.get(client, '/v1/products/'+code+'/where_buy/'+str(CITY), **shop_params)
                if category is not None and state['kb_manifest_day'] != observation_day(time.time()):
                    raise CatalogError('К&Б: сменился день московского каталога.', 'day_changed')
                stamp = now()
                readings = store_results(data, product, targets, stamp)
            except BudgetExceeded:
                stop_reason = 'request_budget'
                break
            except (CatalogError, httpx.HTTPError, ValueError) as error:
                stop_reason = error.code if isinstance(error,CatalogError) else 'product_lookup_unverified'
                failure = code
                break
            processed.append(code)
            unpriced_here = []
            unpriced_availability = {}
            for mobile_id, offer, gap, card in readings:
                outcomes[mobile_id][code] = gap
                if card is not None:
                    cards[mobile_id][code] = card
                if offer is not None:
                    if category is not None:
                        offer.metrics['catalog_read'] = dict(scope='published_category',
                            category_id=category['category_id'], title=category['title'], city_id=CITY,
                            match_query=req.query.lower().replace('ё', 'е').strip())
                        offer.evidence_urls.extend([API+'/v1/products/categories/?city_id='+str(CITY),
                            API+'/v1/products/?city_id='+str(CITY)+'&category_id='+str(category['category_id'])])
                    offers.append(offer)
                elif gap in {'hidden_price','price_missing'}:
                    store_id = targets[mobile_id].id
                    unpriced_here.append(store_id)
                    if card is not None:
                        unpriced_availability[store_id] = card
            if unpriced_here:
                unpriced.append(dict(product_id=code, name=product['name'], measure=product['measure'],
                    store_ids=unpriced_here, catalog_availability_by_store=unpriced_availability,
                    review_reference='mobile:'+code, observed_at=stamp,
                    reason='В ответе этого филиала нет раскрытой числовой цены'))

        end = start+len(processed)
        gaps_by_product = defaultdict(set)
        contexts = []
        for code, store in stores.items():
            gaps = outcomes.get(code, {})
            for sku, cause in gaps.items():
                if cause:
                    gaps_by_product[sku].add(cause)
            counts = Counter(cause for cause in gaps.values() if cause)
            priced = sum(cause is None for cause in gaps.values())
            rows = len(gaps)-counts['shop_not_returned']
            branch_state = ('offers' if priced else 'prices_hidden' if counts['hidden_price'] else
                            'prices_unverified' if gaps else 'no_matches' if state['discovery_complete'] and not products
                            else 'not_checked')
            reason = stop_reason if code in targets else 'За пределами лимита 64 ближайших филиалов'
            contexts.append(dict(store_id=store.id, mobile_shop_id=code, address=store.address, sales_channel='direct',
                 distance_m=store.distance_m, state=branch_state, matched=priced, rows=rows,
                 hidden_price_count=counts['hidden_price'], missing_price_count=counts['price_missing'],
                 context_mismatch_count=counts['shop_context_unverified'], unresolved_price_reasons=dict(counts),
                 reason=reason, truncated=True))

        checkpoint = {
            **state, 'offset':start, 'next_offset':end if end < len(products) else None,
            'product_ids':processed, 'pages_read':len(processed), 'kb_batch_outcomes':outcomes,
            'kb_batch_cards':cards,
            'unresolved_product_ids':sorted(gaps_by_product),
            'unresolved_reasons':{sku:next(iter(reasons)) if len(reasons)==1 else 'some_store_prices_unverified'
                                  for sku,reasons in gaps_by_product.items()},
        }
        checkpoint['kb_retry_after'] = getattr(self,'session',{}).get('retry_after',0) if stop_reason=='rate_limited' else 0
        # A saved candidate prefix can be continued even when this job's request budget is exhausted.
        checkpoint['stop_reason'] = stop_reason if stop_reason not in {'request_budget','time_limit'} else None
        evidence = {'transport':'mobile_http','catalog_channel':'direct','scope':state['scope'],'branches':contexts,
            'unpriced_products':unpriced, 'hidden_price_count':sum(b['hidden_price_count'] for b in contexts),
            'missing_price_count':sum(b['missing_price_count'] for b in contexts),
            'failed_products':['search'] if discovery_stop and discovery_stop != 'request_budget' else [failure] if failure else [],
            'requested_store_count':len(targets),'store_limit':MAX_STORES,
            'discovered_products':len(products),'checked_products':len(processed),
            'manifest_checked_products':end, 'manifest_lookup_finished':end==len(products) and not stop_reason,
            'discovery_complete':state['discovery_complete'],'locator_nearby':len(stores),
            'stop_reason':stop_reason,
            'hidden_price_policy_url':'https://krasnoeibeloe.ru/about/backstage/tsena-ogon/'}
        if category is not None:
            evidence['city_category'] = {name:value for name,value in category.items() if name != 'ids'}
        if products or category is not None and category['complete']:
            evidence['pagination'] = [checkpoint]
        return SourceResult(source='krasnoe_beloe',status='partial' if processed or not failure else 'error',
            error_code=stop_reason, offers=offers, stores=list(stores.values()),
            catalog_price_evidence=offers if category is not None else [],
            read_method='api' if processed or state['discovery_complete'] or category is not None and category['pages_read'] else 'access_check',truncated=True,
            browser_evidence=evidence,
            message=f'К&Б: {end} из {len(products)} кандидатов сохранённой выдачи проверены по филиалам. '
                    'Цена и диапазон наличия из мобильного каталога показаны отдельно. '
                    'Остаток на полке неизвестен.')

    async def read_catalog(self, client, req):
        selection = food_category_selection(req.query)
        if selection is not None:
            self.category_deadline = min(time.monotonic()+65, source_deadline.get() or float('inf'))
        if req.kb_store_id:
            try:
                stores = await self.exact_target(client, req)
            except CatalogError as error:
                if error.code not in {'shop_not_listed', 'shop_context_unverified'}:
                    raise
                state = 'directory_not_listed' if error.code == 'shop_not_listed' else 'context_mismatch'
                return SourceResult(source='krasnoe_beloe', status='partial', read_method='access_check',
                    error_code=error.code, message=str(error),
                    browser_evidence={'transport':'mobile_http', 'failure_scope':'branch',
                                      'branches':[{'store_id':req.kb_store_id, 'state':state,
                                                   'sales_channel':'direct', 'observed_at':now(),
                                                   'directory_outcome':error.code}]})
        else:
            stores = await self.local_targets(client, req)
        if not stores:
            return SourceResult(source='krasnoe_beloe',status='unsupported_region',
                message='В мобильном справочнике Москвы нет К&Б в указанном радиусе.')
        category = None
        if selection is not None:
            products, complete, reason, category = await self.discover_category(client, selection)
        else:
            products, complete, reason = await self.discover(client,req)
        targets = dict(list(stores.items())[:MAX_STORES])
        state = self.manifest(req,targets,products,complete,category)
        limit = CONTINUATION_BATCH if category is not None else MAX_PRODUCTS
        return await self.lookup_batch(client,req,state,stores,min(limit,req.per_source_limit),reason)

    async def continue_catalog(self, client, req, state):
        if state.get('scope') == CATEGORY_SCOPE:
            category = state.get('kb_city_category')
            selection = food_category_selection(req.query)
            if (not usable_category_manifest(category) or selection is None
                    or (category.get('category_id'), category.get('title')) != selection
                    or category.get('city_id') != CITY
                    or category.get('ids') != [product.get('product_id') for product in state['kb_products']]
                    or state['kb_manifest_day'] != observation_day(time.time())):
                raise CatalogError('К&Б: сохранённая категория требует нового чтения.', 'category_context_unverified')
        if self.continuation_scope is None:
            current = defaultdict(list)
            for raw in await self.directory(client):
                current[str(raw.get('shop_id'))].append(raw)
            targets = {code:Store.model_validate(data) for code,data in state['kb_targets'].items()}
            if (not targets or scope_key(targets) != state['kb_scope_key']
                    or any(len(current[code]) != 1 or not same_shop(current[code][0], store, code)
                           for code,store in targets.items())):
                raise CatalogError('К&Б не подтвердил прежний набор филиалов.', 'store_scope_changed')
            self.continuation_scope = targets
        if scope_key(self.continuation_scope) != state['kb_scope_key']:
            raise CatalogError('Набор филиалов не совпадает с сохранённой выдачей.', 'store_scope_changed')
        return await self.lookup_batch(client,req,state,self.continuation_scope,CONTINUATION_BATCH)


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
