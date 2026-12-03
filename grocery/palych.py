"""Moscow Palych preorder catalog, independently selected for each pickup shop."""
import asyncio
import json
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from .budget import BudgetClient, BudgetExceeded

from .models import Offer, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

BASE = 'https://msk.palich.ru'
SELECT = '/local/inc/ajax/step-modal.php'
PRODUCT_PATH = re.compile(r'/catalog/[a-z_\d-]+/(\d+)/[a-z_\d-]+/')
CHANNEL = 'palych_pickup_preorder'
BAKERY_PATH = '/catalog/3pie-01/'
BAKERY_TITLE = 'Пироги, пирожки, выпечка и хлеб'
BAKERY_QUERIES = {'выпечка', BAKERY_TITLE.casefold()}


class EmptyPickupSelector(ValueError):
    pass


def stores_from_page(text, req):
    marker = re.search(r'var shops\s*=\s*', text)
    if not marker:
        raise ValueError('Official shop directory missing')
    rows = json.JSONDecoder().raw_decode(text[marker.end():])[0]
    stores = []
    for row in rows:
        coords = row.get('location') or []
        if len(coords) != 2 or not row.get('address') or not row.get('id'):
            continue
        lat, lon = map(number, coords)
        if lat is None or lon is None:
            continue
        metres = distance(req.location.latitude, req.location.longitude, lat, lon)
        if metres <= req.location.radius_m:
            stores.append(Store(id=str(row['id']), name='У Палыча', address=clean(row['address']),
                latitude=lat, longitude=lon, distance_m=metres))
    return sorted(stores, key=lambda store: store.distance_m)


def selector_identity(layout, store):
    if not re.search(r'\bdata-shops-item=', layout):
        raise EmptyPickupSelector('Official pickup selector contains no shops')
    for tag in re.findall(r'<div\b[^>]*>', layout):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if attrs.get('data-shops-item') != store.id:
            continue
        lat, lon = number(attrs.get('data-lat')), number(attrs.get('data-lon'))
        if lat is None or lon is None or distance(lat, lon, store.latitude, store.longitude) > 30:
            raise ValueError('Selector coordinates disagree with the directory')
        if not attrs.get('data-xml-id'):
            break
        return unescape(attrs['data-xml-id'])
    raise ValueError('Shop is not offered by the pickup selector')


def validate_context(text, store):
    match = re.search(r'<a\b([^>]*class="header-delivery__address-link[^>]*?)>(.*?)</a>', text, re.S)
    if not match or not re.search(r'\bdelivery="2"', match[1]):
        raise ValueError('Pickup catalog is not selected')
    address = re.search(r'<span[^>]*class="header-delivery__address-link-text"[^>]*>(.*?)</span>', match[2], re.S)
    if not address or normalized_address(clean(address[1])) != normalized_address(store.address):
        raise ValueError('Product response names another pickup shop')
    message = re.search(r'<div class="header-delivery__message">(.*?)</div>', text, re.S)
    # Keep the retailer's receipt date without unrelated checkout instructions.
    return re.split(r'\.\s+(?=[А-Я])', clean(message[1]), maxsplit=1)[0] if message else ''


class ProductCards(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards, self.current, self.depth, self.root, self.capture = [], None, 0, 0, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'div':
            self.depth += 1
        classes = (a.get('class') or '').split()
        if tag == 'div' and re.fullmatch(r'productId\d+', a.get('id') or ''):
            self.current = {'id': a['id'].removeprefix('productId')}
            self.root = self.depth
        if self.current is None:
            return
        for cls, field in [('products__item__name', 'name'), ('products__item__price__normal', 'price'),
                           ('delivery-label', 'label')]:
            if cls in classes:
                self.current[field] = ''
                self.capture = (tag, self.depth, field)
                if field == 'name':
                    self.current['url'] = a.get('href', '')
        if 'to_cart' in classes and a.get('data-rel') == self.current['id']:
            self.current['button_price'] = number(a.get('rel'))

    def handle_data(self, text):
        if self.current is not None and self.capture:
            self.current[self.capture[2]] += text

    def handle_endtag(self, tag):
        if self.capture and tag == self.capture[0] and (tag != 'div' or self.depth == self.capture[1]):
            self.capture = None
        if tag == 'div':
            if self.current is not None and self.depth == self.root:
                self.cards.append(self.current)
                self.current, self.capture = None, None
            self.depth = max(0, self.depth - 1)


def card_price(row):
    if clean(row.get('label', '')) != 'МАГАЗИН':
        return None, 'pickup_label_unconfirmed'
    raw = clean(row.get('price', ''))
    if not re.fullmatch(r'\d[\d\s]*(?:[.,]\d+)?\s*₽', raw):
        return None, 'visible_price_unconfirmed'
    price = number(raw)
    if not price or price <= 0 or row.get('button_price') != price:
        return None, 'preorder_price_unconfirmed'
    if not clean(row.get('name')) or not row.get('url','').startswith('/catalog/'):
        return None, 'product_card_unverified'
    return price, None


def parse_card(row, store, stamp, timing):
    price, _ = card_price(row)
    if price is None:
        return None
    return finalize_offer(Offer(id=store.id + ':' + row['id'], catalog_product_id=row['id'], source='u_palycha',
        sales_channel=CHANNEL, name=clean(row.get('name', '')), price_rub=price,
        store=store, store_context_verified=True, fulfillment='pickup', availability='unknown', observed_at=stamp,
        price_context_method='retailer_branch_preorder_catalog',
        price_condition='Предзаказ с получением в магазине' + ('. '+timing if timing else ''),
        url=urljoin(BASE, row['url']), evidence_urls=[BASE + '/shops/', BASE + SELECT, BASE + '/search/'],
        warnings=['Каталог предварительного заказа с получением в выбранном магазине. Цена полки и наличие для покупки сразу не подтверждены.',
                  timing or 'Дата получения заказа неизвестна; оформление заказа не проверялось.', 'КБЖУ не прочитаны.']))


class BakeryPage(ProductCards):
    def __init__(self):
        super().__init__()
        self.active = []
        self.links = []
        self.show_more = []
        self.read_active = False

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        a = dict(attrs)
        classes = (a.get('class') or '').split()
        if tag == 'button' and 'button__plus' in classes:
            self.show_more.append(a.get('data-show-more'))
        if tag == 'a' and 'catalog-pagination__link' in classes:
            self.links.append(a.get('href'))
        if tag == 'span' and 'catalog-pagination__link--active' in classes:
            self.active.append('')
            self.read_active = True

    def handle_data(self, text):
        super().handle_data(text)
        if self.read_active:
            self.active[-1] += text

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == 'span':
            self.read_active = False


def bakery_page_number(url):
    parts = urlsplit(urljoin(BASE, url or ''))
    if (parts.scheme, parts.netloc, parts.path, parts.fragment) != ('https','msk.palich.ru',BAKERY_PATH,''):
        return None
    params = parse_qs(parts.query, keep_blank_values=True)
    if not params:
        return 1
    if set(params) == {'PAGEN_1'} and len(params['PAGEN_1']) == 1:
        value = params['PAGEN_1'][0]
        if re.fullmatch(r'[1-9][0-9]{0,5}', value):
            return int(value)
    return None


def bakery_continuation(parser, page):
    numbered = {bakery_page_number(link) for link in parser.links}
    if [clean(value) for value in parser.active] != [str(page)] or not numbered or None in numbered:
        return None, False
    following = {bakery_page_number(link) for link in parser.show_more}
    if following == {page+1} and page+1 in numbered:
        return urljoin(BASE, parser.show_more[0]), False
    return None, not following and max(numbered) < page


@dataclass
class PickupRead:
    offers: list[Offer]
    truncated: bool
    window: dict | None = None
    category_prices: list[Offer] | None = None

    @property
    def verified(self):
        return self.window is None or self.window['pages_read'] > 0

    @property
    def state(self):
        if not self.verified:
            return 'not_checked' if self.window['stop_reason'] == 'request_budget' else 'unavailable'
        if self.offers:
            return 'offers'
        if self.window and self.window['unique_candidate_skus'] and not self.category_prices:
            return 'prices_unverified'
        return 'no_matches'


def published_stock(response, product_id, path, stores):
    expected_url = BASE + path
    if str(response.url) != expected_url:
        return None
    match = PRODUCT_PATH.fullmatch(path)
    if not match or match[1] != product_id:
        return None
    products = []
    for data in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', response.text, re.S):
        try:
            item = json.loads(data)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get('@type') == 'Product':
            products.append(item)
    if len(products) != 1 or products[0].get('url') != expected_url or not products[0].get('name'):
        return None
    title = re.search(r'<div class="product-shops-head__title">В наличии в (\d+) магазин(?:е|ах)</div>',
                      response.text)
    listing = re.search(r'<ul class="product-shops-list(?: [^"]*)?">(.*?)</ul>', response.text, re.S)
    if not title or not listing:
        return None
    addresses = [normalized_address(clean(entry)) for entry in re.findall(
        r'<div class="product-shops-item__text">([^<]+)</div>', listing[1])]
    if len(addresses) != int(title[1]):
        return None
    store_addresses = [normalized_address(store.address) for store in stores]
    directory_counts = Counter(store_addresses)
    listing_counts = Counter(addresses)
    matches = [
        store.id for store, address in zip(stores, store_addresses)
        if address and directory_counts[address] == listing_counts[address] == 1
    ]
    return {'product_id':product_id, 'name':clean(products[0]['name']), 'url':expected_url,
            'observed_at':now(), 'published_store_rows':len(addresses), 'matched_store_ids':matches}


class Palych:
    id, name, background_http = 'u_palycha', 'У Палыча', True

    def __init__(self, transport):
        self.t = transport

    def client(self):
        return BudgetClient(base_url=BASE, timeout=15, follow_redirects=True,
            headers={'User-Agent':'Mozilla/5.0', 'Cache-Control':'no-cache', 'Accept-Language':'ru-RU'})

    async def local_stores(self, req):
        async with self.client() as client:
            response = await client.get('/shops/'); response.raise_for_status()
            return stores_from_page(response.text, req)

    async def read_bakery(self, client, req, store):
        started = time.monotonic()
        page, url = 1, BASE+BAKERY_PATH
        prices, seen = [], set()
        price_gaps = Counter()
        pages_read, end_reached, stop_reason = 0, False, None
        while time.monotonic() - started < 60:
            try:
                response = await client.get(url, follow_redirects=False)
                response.raise_for_status()
                if bakery_page_number(str(response.url)) != page:
                    raise ValueError('Different preorder category or page')
                timing = validate_context(response.text, store)
                heading = re.search(r'<h1(?:\s[^>]*)?>(.*?)</h1>', response.text, re.S)
                if not heading or clean(heading[1]) != BAKERY_TITLE:
                    raise ValueError('Preorder category heading did not match')
            except BudgetExceeded:
                stop_reason = 'request_budget'
                break
            except httpx.HTTPStatusError as error:
                stop_reason = {401:'needs_login',403:'http_forbidden',429:'rate_limited'}.get(
                    error.response.status_code, 'page_unavailable')
                break
            except (httpx.HTTPError,ValueError,TypeError):
                stop_reason = 'category_context_unverified'
                break
            parsed = BakeryPage()
            parsed.feed(response.text)
            ids = {row['id'] for row in parsed.cards}
            if not ids or [clean(value) for value in parsed.active] != [str(page)]:
                stop_reason = 'pagination_unverified'
                break
            if ids & seen or len(ids) != len(parsed.cards):
                stop_reason = 'overlapping_pages'
                break
            pages_read += 1
            seen.update(ids)
            stamp = now()
            for row in parsed.cards:
                offer = parse_card(row, store, stamp, timing)
                if offer is not None:
                    offer.metrics['catalog_read'] = {
                        'scope':'published_category', 'category_id':'3pie-01',
                        'match_query':clean(req.query).casefold(),
                    }
                    offer.evidence_urls[-1] = str(response.url)
                    prices.append(offer)
                else:
                    price_gaps[card_price(row)[1]] += 1
            following, terminal = bakery_continuation(parsed, page)
            if terminal or not following:
                end_reached = terminal
                stop_reason = None if terminal else 'pagination_unverified'
                break
            page += 1
            url = following
        if not end_reached and stop_reason is None:
            stop_reason = 'time_limit'
        next_page = None if end_reached else page if page > pages_read else None
        offers = [offer for offer in prices if relevance(offer, req)]
        window = {'scope':'pickup_preorder_category','category_id':'3pie-01','title':BAKERY_TITLE,
                  'pages_read':pages_read,'unique_candidate_skus':len(seen),'priced_skus':len(prices),
                  'unresolved_price_reasons':dict(price_gaps),
                  'next_page':next_page,'publisher_total':None,'end_marker_seen':end_reached,
                  'full_assortment_verified':False,'stop_reason':stop_reason}
        if pages_read:
            try:
                self.record_bakery(req, store, seen, prices, pages_read, next_page, end_reached, stop_reason)
            except (OSError,sqlite3.Error):
                window['storage_status'] = 'unavailable'
        return PickupRead(offers[:req.per_source_limit],not end_reached or len(offers)>req.per_source_limit,window,prices)

    def record_bakery(self, req, store, ids, offers, pages, next_page, terminal, reason):
        if not (runtime := getattr(self.t, 'runtime', None)):
            return
        from .catalog_progress import CatalogProgress
        prices = {offer.catalog_product_id:offer.model_dump(include={
            'name','price_rub','price_basis','price_condition','observed_at','sales_channel','price_context_method',
        }) for offer in offers}
        CatalogProgress(runtime).record(self.id, store.model_dump(), CHANNEL, clean(req.query).casefold(), sorted(ids),
            next_offset=[next_page-1,0] if next_page else None, complete=terminal,
            error=reason, pages_read=pages, scope='pickup_preorder_category',
            sku_categories={sku:['3pie-01'] for sku in ids}, sku_prices=prices)

    async def read_store(self, req, store):
        async with self.client() as client:
            response = await client.get('/'); response.raise_for_status()
            response = await client.post(SELECT, data={'modal-step':4, 'modal-city':'Москва', 'modal-delivery-type':2})
            response.raise_for_status()
            identity = selector_identity(response.json().get('layout', ''), store)
            response = await client.post(SELECT, data={'shop':identity, 'lat':store.latitude, 'lon':store.longitude})
            response.raise_for_status()
            if response.json().get('error'):
                raise ValueError('Shop selection rejected')
            if clean(req.query).casefold() in BAKERY_QUERIES:
                return await self.read_bakery(client, req, store)
            response = await client.get('/search/', params={'q':req.query}); response.raise_for_status()
            timing = validate_context(response.text, store)
            parser = ProductCards(); parser.feed(response.text); stamp = now()
            offers = {}
            for row in parser.cards:
                offer = parse_card(row, store, stamp, timing)
                if offer and relevance(offer, req):
                    offers[offer.id] = offer
            # Validate again after reading; no checkout, basket or order mutations.
            response = await client.get('/'); response.raise_for_status(); validate_context(response.text, store)
            return PickupRead(list(offers.values())[:req.per_source_limit], len(offers) > req.per_source_limit)

    async def read_public_stock(self, req, stores, observations):
        async with self.client() as client:
            response = await client.get('/search/', params={'q':req.query})
            response.raise_for_status()
            if response.url.scheme != 'https' or response.url.host != 'msk.palich.ru' or response.url.path != '/search/':
                return
            parser = ProductCards(); parser.feed(response.text)
            candidates = {}
            for row in parser.cards:
                path = row.get('url', '')
                match = PRODUCT_PATH.fullmatch(path)
                if match and match[1] == row['id']:
                    candidates.setdefault(row['id'], path)
            for product_id, path in list(candidates.items())[:min(2, req.per_source_limit)]:
                response = await client.get(path)
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                observation = published_stock(response, product_id, path, stores)
                if observation:
                    observations.append(observation)

    async def search(self, req):
        stores = await self.local_stores(req)
        if not stores:
            return SourceResult(source=self.id, status='unsupported_region', message='В выбранном радиусе нет точек из официального списка У Палыча.')
        gate = asyncio.Semaphore(2)
        async def read(store):
            async with gate:
                try:
                    return await self.read_store(req, store), None
                except EmptyPickupSelector:
                    return None, 'pickup_selector_empty'
                except BudgetExceeded:
                    return None, 'request_budget'
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    return None, 'pickup_context_unverified'
        outcomes = await asyncio.gather(*(read(store) for store in stores))
        results, errors = zip(*outcomes)
        offers = [offer for result in results if result for offer in result.offers]
        branches = [dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                        sales_channel=CHANNEL,
                        state=result.state if result else 'not_checked' if error == 'request_budget' else 'unavailable',
                        reason=error or (result.window or {}).get('stop_reason') if result else error)
                    for store, result, error in zip(stores, results, errors)]
        for branch, result in zip(branches, results):
            if result and result.window:
                branch['category_window'] = result.window
                branch['truncated'] = result.truncated
        verified = sum(bool(result and result.verified) for result in results)
        reason = errors[0] if not verified and len(set(errors)) == 1 else None
        observations = []
        stock_error = None
        missing_pickup = [store for store, error in zip(stores, errors) if error == 'pickup_selector_empty']
        if missing_pickup:
            try:
                await self.read_public_stock(req, missing_pickup, observations)
            except BudgetExceeded:
                stock_error = 'request_budget'
            except (httpx.HTTPError, ValueError):
                stock_error = 'public_stock_unverified'
        return SourceResult(source=self.id, status='partial' if verified else 'error',
            error_code=reason or ('pickup_context_unverified' if not verified else None),
            read_method='api' if verified else 'access_check', observed_at=now(),
            offers=offers, stores=stores, truncated=True,
            catalog_price_evidence=[offer for result in results if result for offer in result.category_prices or []],
            browser_evidence={'catalog_channel':CHANNEL, 'scope':'pickup_preorder', 'branches':branches,
                              'public_stock':{'scope':'published_store_list', 'items':observations,
                                              'stop_reason':stock_error}},
            message=f'Каталог предзаказа У Палыча с получением в {verified} из {len(stores)} найденных магазинов. '
                    'Цена на полке и возможность купить сразу неизвестны. '
                    + ('Есть отдельные наблюдения из опубликованного списка наличия, без цен.' if observations else ''))
