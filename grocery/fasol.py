"""Fasol's own published promotions, hosted on its franchisor's website.

Only /fasol and fasolCategory are read; no METRO retail catalog is requested.
"""
import re
from datetime import datetime, timezone
from urllib.parse import quote

from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import relevance

SITE = 'https://metro-cc.ru/fasol'
API = 'https://api.metro-cc.ru'
GRAPH = 'https://supergraph.metro-cc.ru/graphql'
CATEGORY = '''query FasolProducts($districtId:Int!,$from:Int!,$size:Int!,$inStock:Boolean){
 fasolCategory(districtId:$districtId,inStock:$inStock){id name total start_date end_date
 products(from:$from,size:$size){id article slug name packing{size type}
 stocks{prices_per_unit{price old_price}}}}}'''


def active_period(data, at=None):
    try:
        start = datetime.fromisoformat(data['start_date'].replace('Z', '+00:00'))
        end = datetime.fromisoformat(data['end_date'].replace('Z', '+00:00'))
        at = at or datetime.now(timezone.utc)
        return start <= at <= end
    except (KeyError, ValueError, TypeError):
        return False


def local_stores(rows, req):
    found = []
    for row in rows:
        coords = row.get('coordinates') or {}
        lat, lon = number(coords.get('latitude')), number(coords.get('longitude'))
        if lat is None or lon is None or not row.get('id') or not row.get('districtId') or not row.get('name'):
            continue
        metres = distance(req.location.latitude, req.location.longitude, lat, lon)
        if metres <= req.location.radius_m:
            found.append((Store(id=str(row['id']), name='Фасоль', address=clean(row['name']),
                                latitude=lat, longitude=lon, distance_m=metres), int(row['districtId'])))
    return sorted(found, key=lambda pair: pair[0].distance_m)


def parse_product(raw, store, district, catalog, stamp):
    if district != catalog.get('requested_district') or not active_period(catalog):
        return None
    packing = raw.get('packing') or {}
    if packing.get('type') != 'шт' or number(packing.get('size')) != 1:
        return None  # Weight-based and multi-pack denominators are not verified.
    stocks = raw.get('stocks') or []
    if len(stocks) != 1 or not raw.get('id') or not raw.get('name') or not raw.get('slug'):
        return None
    prices = stocks[0].get('prices_per_unit') or {}
    price, regular = number(prices.get('price')), number(prices.get('old_price'))
    if not price or price <= 0:
        return None
    amount, unit = amount_from_name(raw['name'])
    return finalize_offer(Offer(id=str(raw['id']), catalog_product_id=str(raw.get('article') or raw['id']), source='fasol',
        sales_channel='fasol_promotions', name=clean(raw['name']), price_rub=price,
        regular_price_rub=regular if regular and regular > 0 else None, amount=amount, amount_unit=unit,
        store=store, store_context_verified=True, fulfillment='pickup', availability='unknown', stock=None,
        url=SITE + '/action/' + quote(raw['slug'], safe=''), observed_at=stamp,
        price_context_method='official_district_membership_promotions', price_valid_until=catalog['end_date'],
        evidence_urls=[SITE, SITE + '/action'],
        warnings=['Официальные акции Фасоли для ценового региона, к которому сайт относит этот магазин. Полный ассортимент и фактический остаток неизвестны.',
                  f"Период акции: {catalog['start_date']} — {catalog['end_date']}. КБЖУ не прочитаны."]))


class Fasol:
    id, name, background_http = 'fasol', 'Фасоль', True

    def __init__(self, transport):
        self.t = transport

    async def directory(self):
        page = await self.t.http.get(SITE); page.raise_for_status()
        key = re.search(r'API_KEY:"([A-Za-z0-9]+)"', page.text)
        if not key:
            raise ValueError('Fasol public directory client not found')
        # Public website identifier; not an account credential or OpenAI key.
        directory = API + '/api/v1/' + key[1] + '/fasol'
        cities = await self.t.json(directory + '/cities')
        if cities.get('success') is not True or not isinstance(cities.get('data'), list):
            raise ValueError('Fasol city directory unavailable')
        moscow = [row['id'] for row in cities['data'] if isinstance(row, dict)
                  and type(row.get('id')) is int and clean(row.get('name')).casefold() == 'москва']
        if len(moscow) != 1:
            raise ValueError('Fasol city directory did not identify Moscow')
        data = await self.t.json(directory + '/stores', params={'city':moscow[0]})
        if data.get('success') is not True or not isinstance(data.get('data'), list):
            raise ValueError('Fasol directory unavailable')
        return data['data']

    async def catalog(self, district):
        offers, metadata, total = {}, None, 1
        pages_read = duplicates = 0
        short_page = False
        for offset in range(0, 540, 90):
            if offset >= total:
                break
            data = await self.t.json(GRAPH, method='POST', json={'query':CATEGORY,
                'variables':{'districtId':district, 'from':offset, 'size':90, 'inStock':False}})
            if data.get('errors'):
                raise ValueError('Fasol rejected the catalog query')
            page = (data.get('data') or {}).get('fasolCategory') or {}
            if not active_period(page):
                raise ValueError('Fasol promotion dates are absent or expired')
            if metadata and any(page.get(k) != metadata.get(k) for k in ('id', 'start_date', 'end_date', 'total')):
                raise ValueError('Fasol campaign changed during pagination')
            metadata = page
            total, rows = page.get('total'), page.get('products')
            if (not page.get('id') or type(total) is not int or total < 0 or not isinstance(rows, list)
                    or len(rows) > min(90, max(0, total-offset))):
                raise ValueError('Invalid Fasol promotion page')
            pages_read += 1
            short_page |= len(rows) < min(90, max(0, total-offset))
            for raw in rows:
                if not isinstance(raw, dict) or not raw.get('id'):
                    raise ValueError('Fasol promotion row has no identity')
                sku = str(raw['id'])
                if sku in offers:
                    duplicates += 1
                    if offers[sku] != raw:
                        raise ValueError('Fasol promotion SKU changed during pagination')
                offers.setdefault(sku, raw)
        return {**(metadata or {}), 'products':list(offers.values()), 'requested_district':district,
                'pages_read':pages_read, 'unique_rows':len(offers), 'duplicate_rows':duplicates,
                'truncated':len(offers) != total or bool(duplicates) or short_page}

    async def search(self, req):
        selected = local_stores(await self.directory(), req)
        if not selected:
            return SourceResult(source=self.id, status='unsupported_region',
                message='В официальном списке участников каталога Фасоли нет магазина в заданном радиусе. Цены других точек не подставлены.')
        catalogs = {district:await self.catalog(district) for district in sorted({d for _, d in selected})}
        offers, branches, stamp = [], [], now()
        for store, district in selected:
            catalog = catalogs[district]
            matches = [offer for raw in catalog['products']
                       if (offer := parse_product(raw, store, district, catalog, stamp)) and relevance(offer, req)]
            offers.extend(matches[:req.per_source_limit])
            branches.append(dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                                 district_id=district, state='offers' if matches else 'unavailable' if catalog['truncated'] else 'no_matches',
                                 catalog_incomplete=catalog['truncated'],
                                 sales_channel='fasol_promotions', observed_at=stamp, offers=len(matches)))
        empty_window = all(c['truncated'] and not c['products'] for c in catalogs.values())
        incomplete = any(c['truncated'] for c in catalogs.values())
        note = ' Источник перечислил меньше строк, чем заявил. Наличие конкретного товара по этому ответу не установлено.' if incomplete else ''
        return SourceResult(source=self.id, status='partial', offers=offers, stores=[s for s, _ in selected],
            read_method='access_check' if empty_window else 'api',
            error_code='published_window_incomplete' if empty_window else None,
            truncated=True, observed_at=stamp,
            browser_evidence={'scope':'published_district_promotions', 'branches':branches,
                'campaigns':[{k:v for k,v in c.items() if k not in {'products','images'}} for c in catalogs.values()]},
            message=f'Официальные акции Фасоли для {len(selected)} магазина в радиусе. Привязка магазина к ценовому региону прочитана с сайта. '
                    'Это ограниченные акции; полный ассортимент и остатки неизвестны.'+note)
