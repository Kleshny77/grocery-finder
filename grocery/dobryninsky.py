"""Anonymous native pickup catalog; verify the server-selected store on every page."""
import ast
import html
import re
import warnings
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from .budget import BudgetClient
from .models import Offer, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

BASE = 'https://dobryninski.ru'
CHANNEL = 'dobryninsky_online_pickup'


class _LiteralNames(ast.NodeTransformer):
    def visit_Name(self, node):
        values = {'true': True, 'false': False, 'null': None}
        if node.id not in values:
            raise ValueError('Non-literal catalog value')
        return ast.copy_location(ast.Constant(values[node.id]), node)


def literal(text):
    # The native page emits single-quoted JS objects, not JSON. No JS execution.
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', SyntaxWarning)
        tree = _LiteralNames().visit(ast.parse(text, mode='eval'))
    return ast.literal_eval(tree)


def native_shops(text, req):
    match = re.search(r'shops:\s*(\[.*?\]),\s*smallMap:', text, re.S)
    if not match:
        raise ValueError('Official pickup directory missing')
    stores = []
    for row in literal(match[1]):
        lat, lon = map(float, row['coords'])
        metres = distance(req.location.latitude, req.location.longitude, lat, lon)
        if metres <= req.location.radius_m:
            stores.append(Store(id=str(row['id']), name='Добрынинский',
                address=clean(row['address']), latitude=lat, longitude=lon, distance_m=metres))
    return sorted(stores, key=lambda store: store.distance_m)


def validate_context(text, store):
    match = re.search(r'selected:\s*(\{.*?\}),\s*stores:', text, re.S)
    if not match:
        raise ValueError('Selected pickup context missing')
    selected = literal(match[1])
    coords = selected.get('COORDS') or []
    if (str(selected.get('ZONE')) != store.id or selected.get('TYPE') != 'pickup' or
        normalized_address(selected.get('ADDRESS', '')) != normalized_address(store.address) or
        len(coords) != 2 or distance(store.latitude, store.longitude, float(coords[1]), float(coords[0])) > 15):
        raise ValueError('Retailer selected another branch or mode')


class NextPage(HTMLParser):
    def __init__(self):
        super().__init__(); self.next = None; self.in_next = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'li' and 'bx-pag-next' in a.get('class', '').split():
            self.in_next += 1
        if tag in {'a', 'link'} and (a.get('rel') == 'next' or self.in_next):
            if a.get('href') and a['href'] != '#': self.next = a['href']

    def handle_endtag(self, tag):
        if tag == 'li': self.in_next = 0


def product_offers(text, store, stamp):
    result = []
    for match in re.finditer(r'new JCCatalogItem\((\{.*?\})\);', text, re.S):
        try:
            item = literal(match[1]); product = item['PRODUCT']
            variants = item.get('OFFERS')
            sku = variants[int(item.get('OFFER_SELECTED', 0))] if variants else product
            price = sku['ITEM_PRICES'][int(sku['ITEM_PRICE_SELECTED'])]
            measure = sku.get('MEASURE')
            if measure not in {'шт', 'кг', 'л'} or price.get('CURRENCY') != 'RUB': continue
            current, regular = number(price.get('PRICE')), number(price.get('BASE_PRICE'))
            ratios = sku['ITEM_MEASURE_RATIOS']; selected_ratio = sku['ITEM_MEASURE_RATIO_SELECTED']
            ratio_row = ratios[int(selected_ratio)] if isinstance(ratios, list) else ratios[str(selected_ratio)]
            ratio = number(ratio_row['RATIO'])
            displayed = number(price.get('RATIO_PRICE'))
            if not current or current <= 0 or not ratio or displayed is None: continue
            if abs(displayed - current * ratio) > .02: continue
            # Do not turn a multi-piece order minimum into a single package price.
            if measure == 'шт' and (ratio != 1 or number(price.get('MIN_QUANTITY')) != 1): continue
            link = urljoin(BASE, html.unescape(product['DETAIL_PAGE_URL']).replace('\\/', '/'))
            if urlsplit(link).netloc != 'dobryninski.ru' or not urlsplit(link).path.startswith('/catalog/'): continue
            result.append(finalize_offer(Offer(id=store.id + ':' + str(sku['ID']), source='dobryninsky',
                sales_channel=CHANNEL, catalog_product_id=str(sku['ID']), name=clean(product['NAME']),
                price_rub=current, regular_price_rub=regular if regular and regular > current else None,
                price_basis={'шт': 'package', 'кг': 'kg', 'л': 'liter'}[measure],
                url=link, store=store, store_context_verified=True, fulfillment='pickup',
                price_context_method='native_pickup_zone_address_coordinates_readback',
                availability='unknown', observed_at=stamp,
                evidence_urls=[BASE + '/stores/', BASE + '/ajax/address.php', link],
                warnings=['Цена интернет-каталога самовывоза выбранного филиала. Цена на кассе, КБЖУ и физический остаток не проверены.'])))
        except (ValueError, SyntaxError, TypeError, KeyError, IndexError):
            continue
    return result


class Dobryninsky:
    id, name = 'dobryninsky', 'Добрынинский'
    background_http = True

    def __init__(self, transport): self.t = transport

    def client(self):
        return BudgetClient(base_url=BASE, timeout=20, follow_redirects=True,
                            headers={'User-Agent': 'Mozilla/5.0'})

    async def read_store(self, req, store):
        async with self.client() as client:
            # Establish a separate anonymous session; no user cart or account is used.
            response = await client.get('/stores/'); response.raise_for_status()
            fresh = {s.id: s for s in native_shops(response.text, req)}.get(store.id)
            if not fresh or normalized_address(fresh.address) != normalized_address(store.address):
                raise ValueError('Branch no longer in current directory')
            response = await client.get('/ajax/address.php', params=[('address', fresh.address),
                ('coordinate[]', str(fresh.longitude)), ('coordinate[]', str(fresh.latitude)),
                ('type', 'pickup'), ('recalc', 'Y')])
            response.raise_for_status()
            if response.json().get('status') is not True: raise ValueError('Pickup selection failed')
            path, params = '/catalog/search.php', {'q': req.query}
            offers, pages, limited = {}, 0, False
            while pages < 3:
                response = await client.get(path, params=params); response.raise_for_status()
                validate_context(response.text, fresh)
                pages += 1; stamp = now()
                for offer in product_offers(response.text, fresh, stamp):
                    if relevance(offer, req): offers[offer.id] = offer
                pagination = NextPage(); pagination.feed(response.text)
                limited = bool(pagination.next)
                if not pagination.next or len(offers) >= req.per_source_limit: break
                path = urljoin(BASE, html.unescape(pagination.next)); params = None
                if urlsplit(path).netloc != 'dobryninski.ru' or urlsplit(path).path != '/catalog/search.php':
                    raise ValueError('Unexpected pagination URL')
            return list(offers.values())[:req.per_source_limit], limited or len(offers) > req.per_source_limit, pages

    async def search(self, req):
        async with self.client() as client:
            response = await client.get('/stores/'); response.raise_for_status()
            stores = native_shops(response.text, req)
        offers, branches = [], []
        limited, checked = False, 0
        # Small directory: sequential branch reads keep memory and request bursts low.
        for store in stores:
            branch = {'store_id': store.id, 'address': store.address, 'distance_m': store.distance_m,
                      'sales_channel': CHANNEL}
            try:
                found, truncated, pages = await self.read_store(req, store)
                offers.extend(found); limited |= truncated; checked += 1
                branch.update(state='offers' if found else 'no_matches', offers_count=len(found),
                              pages_read=pages, truncated=truncated)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError):
                branch.update(state='unavailable'); limited = True
            branches.append(branch)
        return SourceResult(source=self.id, status='partial' if checked else 'error' if stores else 'unsupported_region',
            read_method='api' if checked else 'access_check', stores=stores, offers=offers, truncated=limited,
            observed_at=min((o.observed_at for o in offers), default=now()),
            browser_evidence={'catalog_channel': CHANNEL, 'scope': 'selected_store_pickup',
                              'assortment_complete': False, 'branches': branches},
            message=f'Прямой интернет-каталог самовывоза Добрынинского: {checked} из {len(stores)} филиалов. '
                    'Филиал проверяется в ответе каждой страницы. До трёх страниц запроса на магазин; полный ассортимент, КБЖУ и остатки не подтверждены.')
