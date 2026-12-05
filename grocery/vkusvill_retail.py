"""Public branch stock observations and retail prices under the published uniform-price policy.

The stock map verifies exact SKUs and store points. Retail prices require current
policy membership, Moscow product context, and confirmation of the Mini filter.
"""
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from .budget import BudgetExceeded
from .models import Store, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address

BASE = 'https://vkusvill.ru'
POLICY = BASE + '/media/journal/pochemu-tseny-raznye.html'
MINI_FILTER = 'arrFilter_shops_70_11611453'
# This shortlist avoids a policy request for unrelated searches. Membership is
# NEVER established by this list: every qualifying ID is checked in fresh HTML.
POLICY_CANDIDATES = {'173', '731', '22658', '14526', '19081'}
METHOD = 'retailer_uniform_price_policy_and_product_store_stock'
STOCK_MAP = BASE + '/ajax/product_load_map_rests.php'
STOCK_METHOD = 'retailer_exact_sku_stock_map'
LOCATION_PROOFS = json.loads(Path(__file__).with_name('vkusvill-locations.json').read_text())


def location_proof(store, *, native=False):
    prefix = 'native_' if native else ''
    if store.latitude is None or store.longitude is None:
        return None
    for proof in LOCATION_PROOFS:
        if (store.id == proof['store_id'] and
                normalized_address(store.address) == normalized_address(proof['native_address']) and
                distance(store.latitude, store.longitude, proof[prefix+'latitude'], proof[prefix+'longitude']) <= 5):
            return proof
    return None


def reviewed_store_location(store, req):
    proof = location_proof(store, native=True)
    if not proof:
        return store
    return store.model_copy(update={'latitude':proof['latitude'], 'longitude':proof['longitude'],
        'distance_m':distance(req.location.latitude,req.location.longitude,proof['latitude'],proof['longitude'])})


def policy_products(html):
    text = clean(html).casefold()
    if not all(s in text for s in ('единые цены для онлайна и офлайна', 'базовую корзину',
                                   'для москвы и московской области',
                                   'одинаковой и в розничных магазинах, и в интернет-каталоге')):
        return {}
    # Restrict links to the actual policy paragraph, not recommendations/footer.
    paragraphs = re.findall(r'<p\b[^>]*>(.*?)</p>', html, re.S | re.I)
    paragraph = next((p for p in paragraphs if 'единые цены для' in clean(p).casefold()
                      and 'базовую корзину' in clean(p).casefold()), '')
    out = {}
    for href in re.findall(r'href=["\']([^"\']+)["\']', paragraph, re.I):
        url = urljoin(BASE, unescape(href))
        match = re.search(r'-(\d+)(?:\.html|/)$', urlparse(url).path)
        if match and urlparse(url).netloc == 'vkusvill.ru' and urlparse(url).path.startswith('/goods/'):
            out[match[1]] = url
    return out


def mini_ids(html):
    field = re.search(r'<input\b[^>]*\bid=["\']' + MINI_FILTER + r'["\'][^>]*>', html, re.I)
    if not field or not re.search(r'\bchecked\b', field[0], re.I):
        raise ValueError('Mini store filter was not confirmed')
    match = re.search(r'shopListItems\s*=\s*', html)
    if not match:
        raise ValueError('Mini locator missing')
    rows, _ = json.JSONDecoder().raw_decode(html[match.end():])
    if not isinstance(rows, dict) or not rows:
        raise ValueError('Mini locator empty')
    return {str(r['ID']) for r in rows.values()}


def product_jsonld(html, product_id):
    for raw in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        data = json.loads(raw)
        if isinstance(data, dict) and data.get('@type') == 'Product' and str(data.get('sku')) == product_id:
            return data
    raise ValueError('Exact product identity missing')


def native_product(html, product_id):
    region = re.search(r'var\s+regionCoords\s*=\s*\[\s*([\d.]+)\s*,\s*([\d.]+)\s*\]', html)
    if not region or distance(float(region[1]), float(region[2]), 55.753215, 37.622504) > 100:
        raise ValueError('Moscow product region not confirmed')
    data = product_jsonld(html, product_id)
    offer = data.get('offers') or {}
    price = number(offer.get('price'))
    if offer.get('priceCurrency') != 'RUB' or not price or price <= 0:
        raise ValueError('No numeric Moscow price')
    # A discounted online figure is not covered by the ordinary-price rule.
    if re.search(r'Price--old|Price--cross|Product__priceOld', html):
        raise ValueError('Online promotion must not become a retail price')
    return data, price


def local_points(request, stores):
    return {s.id: s for s in stores if s.id and s.address and s.latitude is not None and s.longitude is not None
            and distance(request.location.latitude, request.location.longitude, s.latitude, s.longitude) <= request.location.radius_m}


def public_product_url(url):
    if not isinstance(url, str) or not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme == 'https' and parsed.netloc == 'vkusvill.ru' and parsed.path.startswith('/goods/')


def matches_store_point(point, store, proof):
    geometry = point.get('geometry')
    coords = geometry.get('coordinates') if isinstance(geometry, dict) else None
    if not isinstance(coords, list) or len(coords) != 2 or not all(type(c) in {int,float} for c in coords):
        return False
    if not (-90 <= coords[0] <= 90 and -180 <= coords[1] <= 180):
        return False
    expected = (proof['native_latitude'], proof['native_longitude']) if proof else (store.latitude, store.longitude)
    return distance(*expected, *coords) <= (5 if proof else 30)


def stock_quantity(point):
    properties = point.get('properties')
    label = clean(properties.get('shopRest')) if isinstance(properties, dict) else ''
    match = re.fullmatch(r'(\d+(?:[.,]\d+)?)\s*(шт|кг)\.?', label.casefold())
    if not match:
        return None, None
    quantity = number(match[1])
    unit = 'piece' if match[2] == 'шт' else 'kg'
    if quantity is None or (unit == 'piece' and not quantity.is_integer()):
        return None, None
    return quantity, unit


@dataclass(frozen=True)
class StockPoint:
    store: Store
    quantity: float | None
    unit: str | None
    observed_at: str
    location_links: tuple[str, ...]

    def evidence(self, product_id, page_url):
        state = ('unknown' if self.quantity is None else 'available' if self.quantity > 0 else 'unavailable')
        return {'catalog_product_id':product_id, 'store':self.store.model_dump(), 'state':state,
                'quantity':self.quantity, 'quantity_unit':self.unit, 'observed_at':self.observed_at,
                'method':STOCK_METHOD,
                'evidence_urls':[page_url, STOCK_MAP, BASE + '/shops/', *self.location_links]}


async def stock_map(http, request, product_id, page_url, local):
    # The retailer's map uses the original marker even when a verified storefront is nearer.
    proofs = {sid: proof for sid, store in local.items() if (proof := location_proof(store))}
    lat, lon = request.location.latitude, request.location.longitude
    radius = max([request.location.radius_m] + [
        distance(lat, lon, p['native_latitude'], p['native_longitude'])+2 for p in proofs.values()
    ])
    response = await http.get(STOCK_MAP, params={'id':product_id, 'quantity':1, 'mode':'map_load_region',
        'latitude':lat, 'longitude':lon, 'distance':radius, 'addr':''},
        headers={'X-Requested-With':'XMLHttpRequest', 'Referer':page_url}, follow_redirects=False)
    response.raise_for_status()
    data = response.json()
    points = data.get('shop_points_features') if isinstance(data, dict) else None
    if isinstance(data, dict) and 'shop_points_features' in data and points is None:
        return None  # The public map can omit the entire list for a specific SKU.
    if not isinstance(points, list):
        raise ValueError('Stock map response not recognized')
    by_store = defaultdict(set)
    for point in points:
        if isinstance(point, dict) and (store := local.get(str(point.get('id')))):
            reading = stock_quantity(point) if matches_store_point(point, store, proofs.get(store.id)) else None
            by_store[store.id].add(reading)
    stamp = now()
    observations = []
    for sid, readings in by_store.items():
        if len(readings) != 1 or None in readings:
            continue
        quantity, unit = next(iter(readings))
        observations.append(StockPoint(local[sid], quantity, unit, stamp,
                                       tuple(proofs.get(sid, {}).get('source_urls', ()))))
    return observations


async def exact_stock_evidence(http, request, product_id, card_url, stores):
    local = local_points(request, stores)
    summary = {'scope':'exact_sku_public_stock_map', 'catalog_product_id':product_id,
               'store_count':len(local), 'confirmed_store_count':0, 'unknown_store_count':len(local),
               'price_verified':False, 'full_assortment_verified':False, 'physical_stock_verified':False, 'items':[]}
    if not local or not public_product_url(card_url):
        return {**summary, 'status':'context_unverified'}
    stage = 'product_card'
    try:
        page = await http.get(card_url, follow_redirects=False)
        page.raise_for_status()
        if not public_product_url(str(page.url)):
            raise ValueError('External product card')
        product_jsonld(page.text, product_id)
        stage = 'stock_map'
        observations = await stock_map(http, request, product_id, str(page.url), local)
    except BudgetExceeded:
        return {**summary, 'status':'request_budget', 'failed_stage':stage}
    except httpx.HTTPStatusError as error:
        status = {401:'needs_login', 403:'http_forbidden', 429:'rate_limited'}.get(error.response.status_code, 'read_failed')
        return {**summary, 'status':status, 'failed_stage':stage, 'http_status':error.response.status_code}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {**summary, 'status':'read_failed', 'failed_stage':stage}
    if observations is None:
        return {**summary, 'status':'no_store_readback', 'checked_at':now()}
    known = sum(point.quantity is not None for point in observations)
    return {**summary, 'status':'read', 'checked_at':now(), 'confirmed_store_count':known,
            'unknown_store_count':len(local)-known,
            'items':[point.evidence(product_id, str(page.url)) for point in observations]}


async def retail_offers(http, request, candidates, stores):
    candidates = [o for o in candidates if o.id in POLICY_CANDIDATES]
    if not candidates or not stores:
        return [], {'scope': 'uniform_price_policy_subset', 'qualified_products': 0}
    response = await http.get(POLICY)
    response.raise_for_status()
    policy = policy_products(response.text)
    candidates = [o for o in candidates if o.id in policy]
    if not candidates:
        return [], {'scope': 'uniform_price_policy_subset', 'qualified_products': 0}
    response = await http.get(BASE + '/shops/', params={MINI_FILTER: 'Y', 'set_filter': 'Y'})
    response.raise_for_status()
    excluded = mini_ids(response.text)
    local = {sid:store for sid, store in local_points(request, stores).items()
             if sid not in excluded and 'москва' in clean(store.address).casefold()}
    scoped, checked, failures = [], [], []
    for candidate in candidates[:5]:
        try:
            page = await http.get(policy[candidate.id])
            page.raise_for_status()
            data, price = native_product(page.text, candidate.id)
            points = await stock_map(http, request, candidate.id, str(page.url), local)
            for point in points or []:
                offer = candidate.model_copy(deep=True)
                offer.price_rub, offer.regular_price_rub = price, None
                offer.url = data['url']
                offer.sales_channel = 'vkusvill_base_basket'
                offer.store, offer.fulfillment = point.store, 'pickup'
                offer.store_context_verified = True
                offer.price_context_method = METHOD
                offer.stock = point.quantity if point.unit == 'piece' and offer.price_basis in {'package', 'piece'} else None
                if point.quantity is not None:
                    offer.availability = 'confirmed' if point.quantity > 0 else 'unavailable'
                    offer.stock_observed_at, offer.stock_evidence = point.observed_at, STOCK_METHOD
                offer.observed_at = point.observed_at
                offer.requires_loyalty = False
                offer.warnings = ['Цена «Базовой корзины» по опубликованному правилу ВкусВилла для Москвы; '
                    'остаток конкретного филиала прочитан отдельно. Это ограниченный перечень, не весь каталог. '
                    'Персональные скидки и зелёные ценники не применены; остаток может измениться.']
                observation = point.evidence(candidate.id, str(page.url))
                offer.evidence_urls = [POLICY, *observation['evidence_urls']]
                if point.location_links and (proof := location_proof(point.store)):
                    offer.warnings.append(proof['note'])
                scoped.append(finalize_offer(offer))
            checked.append(candidate.id)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            failures.append(candidate.id)
    return scoped, {'scope': 'uniform_price_policy_subset', 'price_context_method': METHOD,
                    'policy_url': POLICY, 'qualified_products': len(checked),
                    'checked_product_ids': checked, 'failed_product_ids': failures,
                    'excluded_mini_stores': sorted(excluded.intersection(s.id for s in stores)),
                    'branches': [{'store_id': sid, 'state': 'offers'} for sid in sorted({o.store.id for o in scoped})]}
