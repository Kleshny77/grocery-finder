"""Official brand reference only: no invented retail prices or shop stock."""
import asyncio
import re
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import httpx

from .models import Nutrition, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, number
from .ranking import relevance

BASE = 'https://www.ermolino-produkty.ru'


def local_stores(data, req):
    stores = []
    for row in data.get('points', []):
        coords = row.get('coords') or []
        if len(coords) != 2 or not row.get('address'):
            continue
        lat, lon = map(number, coords)
        if lat is None or lon is None:
            continue
        metres = distance(req.location.latitude, req.location.longitude, lat, lon)
        if metres <= req.location.radius_m:
            stores.append(Store(id=str(row['unique_id']), name='Ермолино', address=clean(row['address']),
                                latitude=lat, longitude=lon, distance_m=metres))
    return sorted(stores, key=lambda store: store.distance_m)


def product_links(text):
    links = []
    for href in re.findall(r'<div class="searchresults__item">\s*<a href="([^"]+)"', text):
        url = urljoin(BASE, href)
        if urlsplit(url).netloc == urlsplit(BASE).netloc and re.fullmatch(r'/[^/]+\.htm', urlsplit(url).path):
            links.append(url)
    return list(dict.fromkeys(links))[:6]


def parse_reference(text, url, stamp):
    title = re.search(r'<h1[^>]*>(.*?)</h1>', text, re.S)
    table = re.search(r'<table class="productszoom__infotable">(.*?)</table>', text, re.S)
    if not title or not table:
        return None
    rows = [tuple(map(clean, cells)) for cells in re.findall(r'<tr>\s*<td>(.*?)</td>\s*<td>(.*?)</td>\s*</tr>', table[1], re.S)]
    name = clean(title[1]); amount, unit = amount_from_name(name)
    values, bases, evidence = {}, set(), []
    for label, value in rows:
        low = label.lower().replace(' ', '')
        if low.startswith('вес:') and amount is None:
            amount, unit = amount_from_name(value)
        key = next((key for prefix, key in [('белки','protein'), ('жиры','fat'), ('углеводы','carbs'),
                                            ('клетчатка','fiber'), ('энергетическая','kcal')] if low.startswith(prefix)), None)
        if not key:
            continue
        basis = '100ml' if '100мл' in low else '100g' if '100г' in low else None
        if not basis:
            continue
        if key == 'kcal':
            match = re.search(r'(\d+(?:[.,]\d+)?)\s*ккал', value)
            value_number = number(match[1]) if match else None
        else:
            value_number = number(value)
        if value_number is not None and value_number >= 0:
            values[key] = value_number; bases.add(basis); evidence.append(label + ' ' + value)
    nutrition = Nutrition(basis=next(iter(bases)) if len(bases) == 1 else 'unknown',
                          evidence='; '.join(evidence) or None, **values)
    return dict(source='ermolino', name=name, url=url, amount=amount, amount_unit=unit,
                nutrition=nutrition.model_dump(), price_rub=None, store_context_verified=False,
                availability='unknown', observed_at=stamp, scope='brand_reference_without_prices')


class ErmolinoReference:
    id, name, background_http = 'ermolino', 'Ермолино', True

    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        directory = await self.t.cached_json(BASE + '/magaziny', params={'ac':'coords','cat':2}, ttl=21600)
        stores = local_stores(directory, req)
        page = await self.t.http.get(BASE + '/search_results/', params={'params[search_text]':req.query})
        page.raise_for_status()
        gate = asyncio.Semaphore(2)
        async def read(url):
            async with gate:
                try:
                    response = await self.t.http.get(url); response.raise_for_status()
                    row = parse_reference(response.text, url, now())
                    if row and relevance(SimpleNamespace(**row, sales_channel='brand_reference'), req):
                        return row
                except (httpx.HTTPError, ValueError):
                    pass
        references = [r for r in await asyncio.gather(*(read(u) for u in product_links(page.text))) if r]
        return SourceResult(source=self.id, status='partial', offers=[], stores=stores, truncated=True,
            browser_evidence={'scope':'brand_reference_without_prices', 'products_without_prices':references,
                'hidden_price_count':len(references),
                'branches':[dict(store_id=s.id, address=s.address, distance_m=s.distance_m, state='prices_unpublished') for s in stores]},
            message=f'Прочитан справочник Ермолино: {len(references)} подходящих карточек с данными производителя; '
                    f'в официальном списке {len(stores)} магазинов в радиусе. Цены и ассортимент отдельных точек не опубликованы в прочитанных карточках. '
                    'Эти данные не участвуют в сравнении цен. Проверены первая страница поиска и до шести карточек.')
