"""Official Integration API: exact branch mapping and labelled online pickup prices."""
import asyncio
from urllib.parse import urlencode

import httpx

from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import relevance
from .product_media import attach_photo

BASE = 'https://integration.api.lenta.com'
CHANNEL = 'locc'
PICKUP_CHANNEL = 'lenta_online_pickup'
EXACT_ITEM_CONTEXT = 'lenta_exact_item_store_readback'
EXACT_PICKUP_STOCK = 'lenta_exact_pickup_card'


def directory_groups(rows, req):
    groups = {}
    for row in rows:
        lat, lon = number(row.get('lat')), number(row.get('long'))
        if row.get('type') == 'zoo' or lat is None or lon is None or not row.get('address') or not row.get('id'):
            continue
        metres = distance(req.location.latitude, req.location.longitude, lat, lon)
        if metres > req.location.radius_m:
            continue
        # The directory sometimes retains two TMS IDs for the same physical shop.
        key = (lat, lon, clean(row['address']))
        groups.setdefault(key, []).append(row)
    return sorted(groups.values(), key=lambda group: distance(req.location.latitude, req.location.longitude,
                                                              group[0]['lat'], group[0]['long']))


def match_hub(group, hubs, req):
    aliases = {str(row['id']).lstrip('0') for row in group}
    matches = [hub for hub in hubs if str(hub.get('aliasId')).lstrip('0') in aliases
               and hub.get('shopType') in {'HM', 'SM', 'EC', 'MM'}
               and hub.get('id') and hub.get('address') and number(hub.get('distance')) is not None
               and 0 <= number(hub['distance']) <= 100]
    if len(matches) != 1:
        return None
    hub = matches[0]
    row = next(row for row in group if str(row['id']).lstrip('0') == str(hub['aliasId']).lstrip('0'))
    return Store(id=str(hub['id']), name='Лента', address=clean(hub['address']), latitude=row['lat'], longitude=row['long'],
                 distance_m=distance(req.location.latitude, req.location.longitude, row['lat'], row['long']))


def parse_product(raw, store, stamp, query):
    if str(raw.get('storeId')) != store.id or not raw.get('id') or not raw.get('name'):
        return None
    features, prices = raw.get('features') or {}, raw.get('prices') or {}
    if raw.get('isWeight') is True or features.get('isWeight') is True:
        return None  # The price denominator of variable-weight products is unverified.
    price, regular = number(prices.get('price')), number(prices.get('priceRegular'))
    if not price or price <= 0:
        return None
    amount, unit = amount_from_name(raw['name'])
    warnings = ['Цена онлайн-самовывоза выбранного магазина Ленты. Цена полки и физический остаток отдельно не подтверждены.',
                'КБЖУ в ответе этого API отсутствуют.']
    loyalty = prices.get('isLoyaltyCardPrice') is True
    blocked = raw.get('isBlockedForSale') is True or features.get('isBlockedForSale') is True
    if loyalty:
        warnings.append('Эта цена требует карты Лента; без разрешения цен по карте в рекомендациях не участвует.')
    offer = finalize_offer(Offer(id=str(raw['id']), source='lenta', sales_channel=PICKUP_CHANNEL,
        catalog_product_id=str(raw['id']), name=clean(raw['name']), price_rub=price / 100,
        regular_price_rub=regular / 100 if regular and regular > 0 else None,
        requires_loyalty=loyalty, amount=amount, amount_unit=unit, store=store,
        store_context_verified=True, fulfillment='pickup', availability='unavailable' if blocked else 'unknown', stock=None,
        url=f"https://lenta.com/product/{raw.get('slug', '')}-{raw['id']}/", observed_at=stamp,
        evidence_urls=[BASE + '/catalog/v1/items?' + urlencode(dict(stores=store.id, channel=CHANNEL, retailBrand='lo', query=query))],
        warnings=warnings))
    attach_photo(offer,raw['id'],clean(raw['name']),
                 [row.get('large') or row.get('original') for row in raw.get('images') or [] if isinstance(row,dict)],stamp)
    return offer


def exact_item_request(offer):
    return f'{BASE}/catalog/v1/items/{offer.id}', {
        'stores': offer.store.id, 'channel': CHANNEL, 'retailBrand': 'lo',
    }


def has_exact_pickup_card(offer):
    if (offer.source != 'lenta' or offer.sales_channel != PICKUP_CHANNEL or offer.fulfillment != 'pickup'
            or not offer.store_context_verified or not offer.store or not offer.store.address
            or None in (offer.store.latitude, offer.store.longitude)
            or not offer.id.isascii() or not offer.id.isdecimal() or offer.catalog_product_id != offer.id
            or not offer.store.id.isascii() or not offer.store.id.isdecimal()
            or offer.price_context_method != EXACT_ITEM_CONTEXT or offer.price_basis != 'package'
            or offer.amount is None):
        return False
    url, params = exact_item_request(offer)
    return url + '?' + urlencode(params) in offer.evidence_urls


def exact_pickup_availability(raw):
    features, limit = raw.get('features') or {}, raw.get('saleLimit') or {}
    sale_blocks = [item.get('isBlockedForSale') for item in (raw, features)]
    if any(value is True for value in sale_blocks):
        return 'unavailable'
    if any(value is not None and type(value) is not bool for value in sale_blocks):
        return 'unknown'
    count, minimum, maximum = raw.get('count'), limit.get('minSaleQuantity'), limit.get('maxSaleQuantity')
    if any(value is not None and not pickup_number(value) for value in (count, minimum, maximum)):
        return 'unknown'
    if count == maximum == 0:
        return 'unavailable'
    if None not in (count, minimum, maximum) and 0 < minimum <= maximum <= count:
        return 'confirmed'
    return 'unknown'


def pickup_number(value):
    return type(value) in (int, float) and 0 <= value < float('inf')


def exact_pickup_price(raw, store, stamp, query):
    prices, limits = raw.get('prices'), raw.get('saleLimit') or {}
    if not isinstance(prices, dict) or not pickup_number(prices.get('price')) or prices['price'] <= 0:
        return None
    if any(value is not None and not pickup_number(value) for value in (
        prices.get('priceRegular'), limits.get('minSaleQuantity'), limits.get('foldQuantity'),
    )):
        return None
    if any(prices.get(field) is not None and type(prices[field]) is not bool for field in (
        'isLoyaltyCardPrice', 'isQuantPrice', 'isSubscriptionPrice',
    )):
        return None
    return parse_product_detail({**raw, 'count': None}, store, stamp, query)


def parse_product_detail(raw, store, stamp, query):
    prices = raw.get('prices') or {}
    features = raw.get('features') or {}
    limit = raw.get('saleLimit') or {}
    if (features.get('isPersonalPrice') or prices.get('isQuantPrice')
            or prices.get('isSubscriptionPrice') or number(limit.get('minSaleQuantity')) not in (None, 1)
            or number(limit.get('foldQuantity')) not in (None, 1)):
        return None
    offer = parse_product(raw, store, stamp, query)
    if offer is None:
        return None
    if number(raw.get('count')) == 0 and number(limit.get('maxSaleQuantity')) == 0:
        offer.availability = 'unavailable'
        offer.warnings.append('Карточка выбранного филиала сообщает нулевое количество для онлайн-самовывоза.')
    url, params = exact_item_request(offer)
    offer.price_context_method = EXACT_ITEM_CONTEXT
    offer.evidence_urls = [url + '?' + urlencode(params)]
    return offer


class Lenta:
    id, name, background_http = 'lenta', 'Лента', True

    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        directory = await self.t.cached_json(BASE + '/v1/stores', params={'retailBrand':'lo'}, ttl=21600)
        groups = directory_groups(directory.get('stores', []), req)
        if not groups:
            return SourceResult(source=self.id, status='unsupported_region', message='В официальном списке Ленты нет магазинов в выбранном радиусе. Адрес доставки этим каналом не выбирается.')
        gate = asyncio.Semaphore(2)

        async def read(group):
            row = group[0]
            address=', '.join(filter(None,(row.get('cityName'),row['address'])))
            branch = dict(store_id='tms:' + str(row['id']), address=clean(address),
                          state='unmapped', directory_ids=[str(r['id']) for r in group], sales_channel=PICKUP_CHANNEL)
            store = None
            async with gate:
                try:
                    hubs = await self.t.cached_json(BASE + '/v1/stores/nearest/hub',
                        params={'latitude':row['lat'], 'longitude':row['long'], 'retailBrand':'lo'}, ttl=21600)
                    store = match_hub(group, hubs.get('hubs', []), req)
                    if not store:
                        return [], None, branch, False
                    branch.update(store_id=store.id, address=store.address, distance_m=store.distance_m, state='unavailable')
                    params = dict(stores=store.id, channel=CHANNEL, retailBrand='lo', query=req.query,
                                  limit=req.per_source_limit, offset=0)
                    data = await self.t.json(BASE + '/catalog/v1/items', params=params)
                    stamp = now()
                    if not data.get('items') and number(data.get('total')) == 0:
                        # A query with zero hits does not prove an empty shop.
                        # Distinguish it from an entirely unavailable online catalog.
                        probe = await self.t.json(BASE + '/catalog/v1/items',
                            params=dict(stores=store.id, channel=CHANNEL, retailBrand='lo', limit=1, offset=0))
                        if not probe.get('items') and number(probe.get('total')) == 0:
                            branch.update(state='empty_catalog', observed_at=stamp,
                                          message='API не отдаёт товары даже без поискового фильтра; физический ассортимент неизвестен.')
                            return [], store, branch, True
                    offers = [offer for raw in data.get('items', [])
                              if (offer := parse_product(raw, store, stamp, req.query)) and relevance(offer, req)]
                    wrong_store = sum(str(p.get('storeId')) != store.id for p in data.get('items', []))
                    branch.update(state='offers' if offers else 'context_mismatch' if wrong_store else 'no_matches',
                                  observed_at=stamp, offers=len(offers), rejected_store_contexts=wrong_store)
                    return offers, store, branch, (number(data.get('total')) or 0) > len(data.get('items', []))
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                    branch.update(state='unavailable', error=type(error).__name__)
                    return [], store, branch, False

        results = await asyncio.gather(*(read(group) for group in groups))
        # The public integration directory can resolve a branch whose catalog
        # is empty while the native website uses a newer session/store ID.
        # Retry only those specific branches, with the site's independent
        # directory and per-product TMS alias; never borrow a nearby catalog.
        missing = [(result[1], result[2]['directory_ids']) for result in results
                   if result[1] and result[2]['state'] in {'empty_catalog','unavailable','context_mismatch'}]
        native = None
        if missing and getattr(self.t, 'runtime', None):
            from .lenta_native import LentaNative
            from .budget import BudgetExceeded
            try:
                native = await LentaNative(self.t, missing[:2]).search(req)
            except BudgetExceeded:
                pass  # Preserve already read integration prices on a bounded search.
        branches = [result[2] for result in results]
        if native:
            refreshed = {r['store_id']: r for r in native.browser_evidence.get('branches', [])}
            branches = [{**branch, 'integration_state': branch['state'],
                         'message': native.message, **refreshed[branch['store_id']]}
                        if branch['store_id'] in refreshed else branch for branch in branches]
        read_count = sum(row['state'] in {'offers', 'no_matches'} for row in branches)
        return SourceResult(source=self.id, status='partial' if read_count else 'error',
            offers=[offer for result in results for offer in result[0]] + (native.offers if native else []), stores=[result[1] for result in results if result[1]],
            truncated=any(result[3] for result in results) or read_count < len(groups) or bool(native and native.truncated),
            browser_evidence={'scope':'online_pickup', 'channel':CHANNEL, 'branches':branches,
                              'native_fallback_status':native.status if native else None},
            message=f'Прямой каталог онлайн-самовывоза Ленты: прочитано {read_count} из {len(groups)} магазинов в радиусе. '
                    'Первая страница поиска каждого филиала. Цены по карте отмечены; цена полки и физический остаток неизвестны.')
