"""A deliberately narrow retail channel backed by the retailer's price policy.

This is NOT the general online price copied to nearby shops. Only exact product
links currently present in VV's uniform-price policy qualify. The product page
must still show Moscow, the Mini locator must round-trip its filter, and each
shop must appear in that product's fresh stock response. Everything else stays
unscoped. No personal, green-label or online promotion is inferred.
"""
import json
import re
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from .models import now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address

BASE = 'https://vkusvill.ru'
POLICY = BASE + '/media/journal/pochemu-tseny-raznye.html'
MINI_FILTER = 'arrFilter_shops_70_11611453'
# This shortlist avoids a policy request for unrelated searches. Membership is
# NEVER established by this list: every qualifying ID is checked in fresh HTML.
POLICY_CANDIDATES = {'173', '731', '22658', '14526', '19081'}
METHOD = 'retailer_uniform_price_policy_and_product_store_stock'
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


def native_product(html, product_id):
    region = re.search(r'var\s+regionCoords\s*=\s*\[\s*([\d.]+)\s*,\s*([\d.]+)\s*\]', html)
    if not region or distance(float(region[1]), float(region[2]), 55.753215, 37.622504) > 100:
        raise ValueError('Moscow product region not confirmed')
    for raw in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('@type') != 'Product' or str(data.get('sku')) != product_id:
            continue
        offer = data.get('offers') or {}
        price = number(offer.get('price'))
        if offer.get('priceCurrency') != 'RUB' or not price or price <= 0:
            raise ValueError('No numeric Moscow price')
        # A discounted online figure is not covered by the ordinary-price rule.
        if re.search(r'Price--old|Price--cross|Product__priceOld', html):
            raise ValueError('Online promotion must not become a retail price')
        return data, price
    raise ValueError('Exact product identity missing')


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
    local = {s.id: s for s in stores if s.id not in excluded and 'москва' in clean(s.address).casefold()
             and s.latitude is not None and s.longitude is not None and
             distance(request.location.latitude,request.location.longitude,s.latitude,s.longitude) <= request.location.radius_m}
    # Stock lookup uses the retailer's marker. Fetch only the small extra margin
    # required for reviewed storefronts; the requested radius above stays fixed.
    proofs = {sid:proof for sid,s in local.items() if (proof := location_proof(s))}
    stock_radius = max([request.location.radius_m] + [distance(request.location.latitude,
        request.location.longitude,p['native_latitude'],p['native_longitude'])+2 for p in proofs.values()])
    scoped, checked, failures = [], [], []
    for candidate in candidates[:5]:
        try:
            page = await http.get(policy[candidate.id])
            page.raise_for_status()
            data, price = native_product(page.text, candidate.id)
            response = await http.get(BASE + '/ajax/product_load_map_rests.php',
                params={'id': candidate.id, 'quantity': 1, 'mode': 'map_load_region',
                        'latitude': request.location.latitude, 'longitude': request.location.longitude,
                        'distance': stock_radius, 'addr': ''},
                headers={'X-Requested-With': 'XMLHttpRequest', 'Referer': str(page.url)})
            response.raise_for_status()
            points = response.json()['shop_points_features']
            stamp = now()
            for point in points:
                store = local.get(str(point.get('id')))
                coords = point.get('geometry', {}).get('coordinates')
                if not store or not isinstance(coords, list) or len(coords) != 2:
                    continue
                proof = proofs.get(store.id)
                expected = (proof['native_latitude'],proof['native_longitude']) if proof else (store.latitude,store.longitude)
                if distance(*expected, *coords) > (5 if proof else 30):
                    continue
                label = clean(point.get('properties', {}).get('shopRest'))
                stock = number(label) if re.fullmatch(r'\d+(?:[.,]\d+)?\s*(?:шт|кг)', label) else None
                offer = candidate.model_copy(deep=True)
                offer.price_rub, offer.regular_price_rub = price, None
                offer.url = data['url']
                offer.sales_channel = 'vkusvill_base_basket'
                offer.store, offer.fulfillment = store, 'pickup'
                offer.store_context_verified = True
                offer.price_context_method = METHOD
                offer.stock = stock
                offer.availability = 'confirmed' if stock and stock > 0 else 'unavailable' if stock == 0 else 'unknown'
                offer.observed_at = stamp
                offer.requires_loyalty = False
                offer.warnings = ['Цена «Базовой корзины» по опубликованному правилу ВкусВилла для Москвы; '
                    'остаток конкретного филиала прочитан отдельно. Это ограниченный перечень, не весь каталог. '
                    'Персональные скидки и зелёные ценники не применены; остаток может измениться.']
                offer.evidence_urls = [POLICY, str(page.url), str(response.url), BASE + '/shops/']
                if proof:
                    offer.evidence_urls.extend(proof['source_urls'])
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
