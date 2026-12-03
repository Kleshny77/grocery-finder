"""Moscow Palych preorder catalog, independently selected for each pickup shop."""
import asyncio
import json
import re
from collections import Counter
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx
from .budget import BudgetClient, BudgetExceeded

from .models import Offer, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

BASE = 'https://msk.palich.ru'
SELECT = '/local/inc/ajax/step-modal.php'
PRODUCT_PATH = re.compile(r'/catalog/[a-z_\d-]+/(\d+)/[a-z_\d-]+/')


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
        classes = a.get('class', '').split()
        if tag == 'div' and re.fullmatch(r'productId\d+', a.get('id', '')):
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


def parse_card(row, store, stamp, timing):
    raw = clean(row.get('price', ''))
    if not re.fullmatch(r'\d[\d\s]*(?:[.,]\d+)?\s*₽', raw) or clean(row.get('label', '')) != 'МАГАЗИН':
        return None
    price = number(raw)
    url = row.get('url', '')
    if not price or price <= 0 or row.get('button_price') != price or not url.startswith('/catalog/'):
        return None
    return finalize_offer(Offer(id=store.id + ':' + row['id'], catalog_product_id=row['id'], source='u_palycha',
        sales_channel='palych_pickup_preorder', name=clean(row.get('name', '')), price_rub=price,
        store=store, store_context_verified=True, fulfillment='pickup', availability='unknown', observed_at=stamp,
        url=urljoin(BASE, url), evidence_urls=[BASE + '/shops/', BASE + SELECT, BASE + '/search/'],
        warnings=['Каталог предварительного заказа с получением в выбранном магазине. Цена полки и наличие для покупки сразу не подтверждены.',
                  timing or 'Дата получения заказа неизвестна; оформление заказа не проверялось.', 'КБЖУ не прочитаны.']))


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
            return list(offers.values())[:req.per_source_limit], len(offers) > req.per_source_limit, timing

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
        offers = [offer for result in results if result for offer in result[0]]
        branches = [dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                        state='not_checked' if error == 'request_budget' else 'unavailable' if error
                        else 'offers' if result[0] else 'no_matches', reason=error)
                    for store, result, error in zip(stores, results, errors)]
        verified = sum(result is not None for result in results)
        reason = errors[0] if not verified and len(set(errors)) == 1 else None
        observations = []
        stock_error = None
        if reason == 'pickup_selector_empty':
            try:
                await self.read_public_stock(req, stores, observations)
            except BudgetExceeded:
                stock_error = 'request_budget'
            except (httpx.HTTPError, ValueError):
                stock_error = 'public_stock_unverified'
        return SourceResult(source=self.id, status='partial' if verified else 'error',
            error_code=reason or ('pickup_context_unverified' if not verified else None),
            read_method='api' if verified else 'access_check', observed_at=now(),
            offers=offers, stores=stores, truncated=True,
            browser_evidence={'catalog_channel':'palych_pickup_preorder', 'scope':'pickup_preorder', 'branches':branches,
                              'public_stock':{'scope':'published_store_list', 'items':observations,
                                              'stop_reason':stock_error}},
            message=f'Каталог предзаказа У Палыча с получением в {verified} из {len(stores)} найденных магазинов. '
                    'Цена на полке и возможность купить сразу неизвестны. '
                    + ('Есть отдельные наблюдения из опубликованного списка наличия, без цен.' if observations else ''))
