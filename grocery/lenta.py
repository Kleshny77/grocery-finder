"""Official Integration API: exact branch mapping and labelled online pickup prices."""
import asyncio
from collections import Counter
from dataclasses import dataclass, field
from math import isfinite
import re
from urllib.parse import urlencode

import httpx

from .budget import BudgetExceeded
from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance
from .product_media import attach_photo

BASE = 'https://integration.api.lenta.com'
CHANNEL = 'locc'
PICKUP_CHANNEL = 'lenta_online_pickup'
EXACT_PRICE_CONTEXT = 'lenta_exact_item_store_readback'
PICKUP_AVAILABILITY_EVIDENCE = 'lenta_exact_item_sale_limits'
NUTRITION_MISSING_WARNING = 'КБЖУ в ответе этого API отсутствуют.'
HUB_FORMATS = {'hypermarket': 'HM', 'supermarket': 'SM'}
PROYEZD = re.compile(r'(?<![\w-])(?:проезд|пр\s*-\s*д)(?![\w-])', re.IGNORECASE)
ACCESS_STOPS = {401:'needs_login', 403:'http_forbidden', 429:'rate_limited'}


def search_window(rows, store_code, reported_count):
    """Count verified rows by SKU and category within this search page."""
    ids, categories = set(), {}
    for row in rows:
        if str(row.get('storeId')).lstrip('0') != str(store_code).lstrip('0') or not row.get('id'):
            continue
        sku = str(row['id'])
        ids.add(sku)
        if category := row.get('categoryId'):
            categories.setdefault(str(category), set()).add(sku)
    return {
        'source_reported_count': reported_count,
        'unique_candidate_skus': len(ids),
        'category_candidate_counts': {category: len(skus) for category, skus in sorted(categories.items())},
    }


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


def catalog_address(value):
    remaining, markers = PROYEZD.subn('', value)
    if markers == 1:
        # The same public address can have the road type before or after its name.
        return normalized_address(remaining) + ':проезд'
    return normalized_address(value)


def directory_address_matches(row, selected):
    address = catalog_address(selected)
    if not address:
        return False
    with_city = ', '.join(filter(None, (row.get('cityName'), row['address'])))
    return address in {catalog_address(row['address']), catalog_address(with_city)}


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
    if not directory_address_matches(row, hub['address']):
        return None
    return Store(id=str(hub['id']), name='Лента', address=clean(hub['address']), latitude=row['lat'], longitude=row['long'],
                 distance_m=distance(req.location.latitude, req.location.longitude, row['lat'], row['long']))


def single_item_price(raw):
    features, prices = raw.get('features') or {}, raw.get('prices') or {}
    limit = raw.get('saleLimit') or {}
    return (not features.get('isPersonalPrice') and not prices.get('isQuantPrice')
            and not prices.get('isSubscriptionPrice') and number(limit.get('minSaleQuantity')) in (None, 1)
            and number(limit.get('foldQuantity')) in (None, 1))


def is_weighted(raw):
    return raw.get('isWeight') is True or (raw.get('features') or {}).get('isWeight') is True


def weight_price_matches(prices, rate_key, estimate_key, grams):
    rate, estimate = prices.get(rate_key), prices.get(estimate_key)
    return (type(rate) is int and rate > 0 and type(estimate) is int and estimate > 0
            and abs(rate * grams - estimate * 1000) <= 500)


def verified_weight_price(raw):
    weight, prices = raw.get('weight') or {}, raw.get('prices') or {}
    grams = weight.get('net')
    # Lenta displays cost per kg and price for the estimated piece. Require a
    # nontrivial weight and corroborate both amounts to the published kopeck.
    if (type(grams) is not int or grams <= 0 or grams == 1000
            or raw.get('isWeight') is False or (raw.get('features') or {}).get('isWeight') is False
            or prices.get('cost') == prices.get('price')
            or not weight_price_matches(prices, 'cost', 'price', grams)):
        return False
    return (prices.get('costRegular') is None and prices.get('priceRegular') is None
            or weight_price_matches(prices, 'costRegular', 'priceRegular', grams))


def pickup_price_issue(raw):
    if not raw.get('name'):
        return 'label_missing'
    if any(raw.get(field) is not None and not isinstance(raw[field],dict)
           for field in ('prices','saleLimit','features','weight')):
        return 'price_terms_unverified'
    prices = raw.get('prices') or {}
    if not single_item_price(raw):
        return 'price_terms_unverified'
    if is_weighted(raw):
        return None if verified_weight_price(raw) else 'weight_price_basis_unverified'
    price = number(prices.get('price'))
    if not price or not isfinite(price) or price <= 0:
        return 'price_missing'
    return None


def product_images(raw):
    images = raw.get('images')
    if not isinstance(images,list):
        return []
    return [row.get('large') or row.get('original') or row.get('pathLarge') or row.get('pathOriginal')
            for row in images if isinstance(row,dict)]


def catalog_params(store, query=None, *, offset=None, limit=None, category=None):
    params = dict(stores=store.id, channel=CHANNEL, retailBrand='lo')
    if query is not None:
        params['query'] = query
    if offset is not None:
        params.update(offset=offset, limit=limit)
    if category is not None:
        params['categoryId'] = category
    return params


def exact_item_url(sku):
    return f'{BASE}/catalog/v1/items/{sku}'


def has_saved_exact_pickup_identity(offer):
    return (offer.sales_channel == PICKUP_CHANNEL and offer.fulfillment == 'pickup'
            and offer.store_context_verified and offer.store is not None
            and offer.id.isascii() and offer.id.isdecimal() and offer.catalog_product_id == offer.id
            and offer.store.id.isascii() and offer.store.id.isdecimal()
            and offer.price_context_method == EXACT_PRICE_CONTEXT
            and exact_item_url(offer.id) + '?' + urlencode(catalog_params(offer.store)) in offer.evidence_urls)


def parse_product(raw, store, stamp, query, *, offset=None, limit=None, category=None):
    if str(raw.get('storeId')) != store.id or not raw.get('id') or pickup_price_issue(raw):
        return None
    features, prices = raw.get('features') or {}, raw.get('prices') or {}
    weighted = is_weighted(raw)
    price = number(prices.get('cost' if weighted else 'price'))
    regular = number(prices.get('costRegular' if weighted else 'priceRegular'))
    amount, unit = (None, 'unknown') if weighted else amount_from_name(raw['name'])
    warnings = ['Цена онлайн-самовывоза выбранного магазина Ленты. Цена полки и физический остаток отдельно не подтверждены.',
                NUTRITION_MISSING_WARNING]
    loyalty = prices.get('isLoyaltyCardPrice') is True
    blocked = raw.get('isBlockedForSale') is True or features.get('isBlockedForSale') is True
    if loyalty:
        warnings.append('Эта цена требует карты Лента; без разрешения цен по карте в рекомендациях не участвует.')
    params = catalog_params(store, query, offset=offset, limit=limit, category=category)
    offer = finalize_offer(Offer(id=str(raw['id']), source='lenta', sales_channel=PICKUP_CHANNEL,
        catalog_product_id=str(raw['id']), name=clean(raw['name']), price_rub=price / 100,
        regular_price_rub=regular / 100 if regular and isfinite(regular) and regular > 0 else None,
        requires_loyalty=loyalty, amount=amount, amount_unit=unit, price_basis='kg' if weighted else 'package', store=store,
        store_context_verified=True, fulfillment='pickup', availability='unavailable' if blocked else 'unknown', stock=None,
        url=f"https://lenta.com/product/{raw.get('slug', '')}-{raw['id']}/", observed_at=stamp,
        evidence_urls=[BASE + '/catalog/v1/items?' + urlencode(params)],
        warnings=warnings))
    if weighted:
        offer.metrics['weight_price'] = {'display_price_rub':offer.price_rub, 'display_mass_g':1000,
            'estimated_piece_rub':prices['price'] / 100, 'estimated_piece_g':raw['weight']['net']}
    attach_photo(offer, raw['id'], offer.name, product_images(raw), stamp)
    return offer


def pickup_availability(card):
    def quantity(value):
        return value if type(value) in (int,float) and 0 <= value <= 1_000_000_000 else None

    features = card.get('features')
    limits = card.get('saleLimit') if isinstance(card.get('saleLimit'),dict) else {}
    count = quantity(card.get('count'))
    minimum, maximum = (quantity(limits.get(key)) for key in ('minSaleQuantity','maxSaleQuantity'))
    blocked = card.get('isBlockedForSale') is True or (
        isinstance(features,dict) and features.get('isBlockedForSale') is True)
    status = 'unknown'
    if blocked or count == maximum == 0:
        status = 'unavailable'
    elif all(value is not None for value in (count,minimum,maximum)) and 0 < minimum <= maximum <= count:
        status = 'available'
    return {'published_availability':status,'catalog_count':count,'min_sale_quantity':minimum,
            'max_sale_quantity':maximum,'blocked_for_sale':blocked}


def pickup_availability_metric(offer, card, stamp):
    state = card.get('published_availability')
    if state not in ('available','unavailable'):
        return None
    return {'scope':'selected_store_online_pickup', 'evidence':PICKUP_AVAILABILITY_EVIDENCE,
            'state':state, 'sku':offer.catalog_product_id, 'store_id':offer.store.id, 'observed_at':stamp,
            'physical_stock_verified':False}


def parse_product_detail(raw, store, stamp, query):
    offer = parse_product(raw, store, stamp, query)
    if offer is None:
        return None
    limit = raw.get('saleLimit') or {}
    if number(raw.get('count')) == 0 and number(limit.get('maxSaleQuantity')) == 0:
        offer.availability = 'unavailable'
        offer.warnings.append('Карточка выбранного филиала сообщает нулевое количество для онлайн-самовывоза.')
    offer.price_context_method = EXACT_PRICE_CONTEXT
    offer.evidence_urls = [exact_item_url(offer.id) + '?' + urlencode(catalog_params(store))]
    if availability := pickup_availability_metric(offer,pickup_availability(raw),stamp):
        offer.metrics['catalog_availability'] = availability
    return offer


def page_error(items, store_id, offset, limit, total):
    if any(str(row.get('storeId')) != store_id for row in items):
        return 'context_unverified'
    if any(not row.get('id') for row in items):
        return 'sku_missing'
    if len({str(row['id']) for row in items}) != len(items):
        return 'overlapping_pages'
    if type(total) is not int or total < offset or len(items) != min(limit, total - offset):
        return 'pagination_unverified'
    return None


def addressed_prices(items, store, stamp, query, offset, limit, *, category=None):
    local = [row for row in items if str(row.get('storeId')) == store.id]
    counts = Counter(str(row.get('id')) for row in local)
    return [offer for row in local if counts[str(row.get('id'))] == 1
            and (offer := parse_product(row, store, stamp, query, offset=offset, limit=limit, category=category))]


@dataclass
class BranchRead:
    evidence: dict
    store: Store | None = None
    offers: list[Offer] = field(default_factory=list)
    prices: list[Offer] = field(default_factory=list)
    page: dict | None = None
    truncated: bool = True


class Lenta:
    id, name, background_http = 'lenta', 'Лента', True

    def __init__(self, transport):
        self.t = transport
        self.continuation_state = None
        self.verify_boundary = True

    async def directory(self):
        directory = await self.t.cached_json(BASE + '/v1/stores', params={'retailBrand':'lo'}, ttl=21600)
        return directory.get('stores', [])

    async def read_page(self, store, query, offset, limit, *, category=None):
        params = catalog_params(store, query, offset=offset, limit=limit, category=category)
        data = await self.t.json(BASE + '/catalog/v1/items', params=params)
        items = data.get('items') if isinstance(data, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError('Missing search rows')
        return items, data.get('total')

    @staticmethod
    def page_state(store, query, items, priced, offset, limit, total):
        end = offset + len(items)
        priced_ids = {offer.id for offer in priced}
        unresolved = {str(row['id']):pickup_price_issue(row) or 'price_unverified'
                      for row in items if str(row['id']) not in priced_ids}
        return {
            'source':'lenta', 'store':store.model_dump(), 'sales_channel':PICKUP_CHANNEL,
            'scope':'search_results', 'query':query, 'offset':offset, 'limit':limit,
            'next_offset':end if end < total else None, 'total_index_hits':total,
            'product_ids':[str(row['id']) for row in items],
            'sku_categories':{str(row['id']):[str(row['categoryId'])] if row.get('categoryId') else []
                              for row in items},
            'unresolved_product_ids':sorted(unresolved), 'unresolved_reasons':unresolved,
        }

    async def resolve_group(self, group, req):
        row = group[0]
        hubs = await self.t.cached_json(BASE + '/v1/stores/nearest/hub',
            params={'latitude':row['lat'], 'longitude':row['long'], 'retailBrand':'lo'}, ttl=21600)
        hubs = hubs.get('hubs', [])
        store = match_hub(group, hubs, req)
        formats = {item.get('type') for item in group}
        store_format = None
        if store and len(formats) == 1 and (expected_type := HUB_FORMATS.get(row.get('type'))):
            if {h.get('shopType') for h in hubs if str(h.get('id')) == store.id} == {expected_type}:
                store_format = row['type']
        return store, store_format

    async def continue_search(self, req, groups):
        from .continuation import same_branch
        from .lenta_catalog import category_error, category_id, http_failure, read_window, store_menu

        state = self.continuation_state
        expected = Store.model_validate(state['store'])
        matching = [group for group in groups if any(directory_address_matches(row, expected.address) for row in group)]
        if len(matching) != 1:
            return SourceResult(source=self.id, status='error', error_code='context_unverified')
        try:
            store, store_format = await self.resolve_group(matching[0], req)
            if not store or not same_branch(store, expected):
                return SourceResult(source=self.id, status='error', error_code='context_unverified')
            if category_id(state) is not None:
                menu, menu_digest, _ = await store_menu(self, store, store_format)
                return await read_window(self, store, state, menu, menu_digest)
            offset, limit = state['next_offset'], state['limit']
            if offset and self.verify_boundary:
                prior, prior_total = await self.read_page(store, req.query, state['offset'], limit)
                error = page_error(prior, store.id, state['offset'], limit, prior_total)
                if error:
                    return SourceResult(source=self.id, status='error', error_code=error)
                if prior_total != state['total_index_hits'] or [str(row['id']) for row in prior] != state['product_ids']:
                    return self.changed_page(store)
            items, total = await self.read_page(store, req.query, offset, limit)
        except BudgetExceeded:
            return SourceResult(source=self.id, status='partial', error_code='request_budget')
        except httpx.HTTPStatusError as error:
            status = ACCESS_STOPS.get(error.response.status_code, 'http_error')
            if category_id(state) is not None:
                failure = http_failure(error)
                status = failure['error_code']
                return SourceResult(source=self.id, status='error', error_code=status,
                                    browser_evidence={'read_failure':failure,'failure_scope':'source'}
                                    if status in ACCESS_STOPS.values() else {})
            return SourceResult(source=self.id, status='error', error_code=status)
        except ValueError as error:
            if category_id(state) is not None:
                return SourceResult(source=self.id, status='error', error_code=category_error(error))
            return SourceResult(source=self.id, status='error', error_code='pagination_unverified')
        except (httpx.HTTPError, KeyError, TypeError):
            return SourceResult(source=self.id, status='error', error_code='pagination_unverified')
        if any(str(row.get('storeId')) != store.id for row in items):
            return SourceResult(source=self.id, status='error', error_code='context_unverified')
        if offset and type(total) is int and total != state['total_index_hits']:
            return self.changed_page(store)
        if error := page_error(items, store.id, offset, limit, total):
            return SourceResult(source=self.id, status='error', error_code=error)
        if offset and set(state.get('seen_ids', ())) & {str(row['id']) for row in items}:
            return self.changed_page(store)
        stamp = now()
        priced = addressed_prices(items, store, stamp, req.query, offset, limit)
        offers = [offer for offer in priced if relevance(offer, req)]
        page = self.page_state(store, req.query, items, priced, offset, limit, total)
        state = 'offers' if offers else 'prices_unverified' if items and not priced else 'no_matches'
        branch = dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                      state=state, sales_channel=PICKUP_CHANNEL,
                      observed_at=stamp, store_format=store_format, offers=len(offers),
                      search_window=search_window(items, store.id, total))
        return SourceResult(source=self.id, status='partial', stores=[store], offers=offers,
            catalog_price_evidence=priced, truncated=page['next_offset'] is not None,
            browser_evidence={'scope':'online_pickup', 'channel':CHANNEL, 'branches':[branch], 'pagination':[page]})

    def changed_page(self, store):
        return SourceResult(source=self.id, status='partial', error_code='page_changed', stores=[store],
            browser_evidence={'pagination_restart_store_id':store.id})

    async def search(self, req):
        try:
            directory = await self.directory()
        except BudgetExceeded:
            return SourceResult(source=self.id, status='partial', error_code='request_budget')
        except httpx.HTTPStatusError as error:
            return SourceResult(source=self.id, status='error',
                                error_code=ACCESS_STOPS.get(error.response.status_code, 'http_error'))
        groups = directory_groups(directory, req)
        if self.continuation_state is not None:
            return await self.continue_search(req, groups)
        if not groups:
            return SourceResult(source=self.id, status='unsupported_region', message='В официальном списке Ленты нет магазинов в выбранном радиусе. Адрес доставки этим каналом не выбирается.')
        gate = asyncio.Semaphore(2)

        async def read(group):
            row = group[0]
            address=', '.join(filter(None,(row.get('cityName'),row['address'])))
            branch = dict(store_id='tms:' + str(row['id']), address=clean(address),
                          state='unmapped', directory_ids=[str(r['id']) for r in group], store_format=None,
                          sales_channel=PICKUP_CHANNEL)
            store = None
            async with gate:
                try:
                    store, store_format = await self.resolve_group(group, req)
                    if not store:
                        return BranchRead(branch)
                    branch.update(store_id=store.id, address=store.address, distance_m=store.distance_m,
                                  state='unavailable', store_format=store_format)
                    limit = req.per_source_limit
                    items, total = await self.read_page(store, req.query, 0, limit)
                    stamp = now()
                    if not items and total == 0:
                        # A query with zero hits does not prove an empty shop.
                        # Distinguish it from an entirely unavailable online catalog.
                        probe = await self.t.json(BASE + '/catalog/v1/items',
                            params=dict(stores=store.id, channel=CHANNEL, retailBrand='lo', limit=1, offset=0))
                        if not probe.get('items') and number(probe.get('total')) == 0:
                            branch.update(state='empty_catalog', observed_at=stamp,
                                          message='API не отдаёт товары даже без поискового фильтра; физический ассортимент неизвестен.')
                            return BranchRead(branch, store)
                        if not any(isinstance(row, dict) and str(row.get('storeId')) == store.id and row.get('id')
                                   for row in probe.get('items', [])):
                            branch.update(state='context_mismatch', observed_at=stamp, stop_reason='context_unverified')
                            return BranchRead(branch, store)
                    priced = addressed_prices(items, store, stamp, req.query, 0, limit)
                    offers = [offer for offer in priced if relevance(offer, req)]
                    wrong_store = sum(str(p.get('storeId')) != store.id for p in items)
                    error = page_error(items, store.id, 0, limit, total)
                    page = None if error else self.page_state(store, req.query, items, priced, 0, limit, total)
                    branch_state = ('offers' if offers else 'context_mismatch' if wrong_store else
                                    'unavailable' if error else 'prices_unverified' if items and not priced else 'no_matches')
                    branch.update(state=branch_state, observed_at=stamp, offers=len(offers), rejected_store_contexts=wrong_store,
                                  stop_reason=error, search_window=search_window(items, store.id, total if not error else None))
                    return BranchRead(branch, store, offers, prices=priced, page=page,
                                      truncated=page is None or page['next_offset'] is not None)
                except BudgetExceeded:
                    branch.update(state='unavailable', stop_reason='request_budget')
                    return BranchRead(branch, store)
                except httpx.HTTPStatusError as error:
                    branch.update(state='unavailable', stop_reason=ACCESS_STOPS.get(error.response.status_code))
                    return BranchRead(branch, store)
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                    branch.update(state='unavailable', error=type(error).__name__)
                    return BranchRead(branch, store)

        results = await asyncio.gather(*(read(group) for group in groups))
        # The public integration directory can resolve a branch whose catalog
        # is empty while the native website uses a newer session/store ID.
        # Retry only those specific branches, with the site's independent
        # directory and per-product TMS alias; never borrow a nearby catalog.
        missing = [(result.store, result.evidence['directory_ids']) for result in results
                   if result.store and result.evidence['state'] in {'empty_catalog','unavailable','context_mismatch'}
                   and result.evidence.get('stop_reason') not in {*ACCESS_STOPS.values(), 'request_budget'}]
        native = None
        if missing and getattr(self.t, 'runtime', None):
            from .lenta_native import LentaNative
            try:
                native = await LentaNative(self.t, missing[:2]).search(req)
            except BudgetExceeded:
                pass  # Preserve already read integration prices on a bounded search.
        branches = [result.evidence for result in results]
        if native:
            refreshed = {r['store_id']: r for r in native.browser_evidence.get('branches', [])}
            branches = [{**branch, 'integration_state': branch['state'],
                         'message': native.message, **refreshed[branch['store_id']]}
                        if branch['store_id'] in refreshed else branch for branch in branches]
        read_count = sum(row['state'] in {'offers', 'no_matches', 'prices_unverified'} for row in branches)
        return SourceResult(source=self.id, status='partial' if read_count else 'error',
            offers=[offer for result in results for offer in result.offers] + (native.offers if native else []),
            stores=[result.store for result in results if result.store],
            catalog_price_evidence=[offer for result in results for offer in result.prices],
            truncated=any(result.truncated for result in results) or read_count < len(groups) or bool(native and native.truncated),
            browser_evidence={'scope':'online_pickup', 'channel':CHANNEL, 'branches':branches,
                              'pagination':[r.page for r in results if r.page is not None],
                              'native_fallback_status':native.status if native else None},
            message=f'Прямой каталог онлайн-самовывоза Ленты: прочитано {read_count} из {len(groups)} магазинов в радиусе. '
                    'Первая страница поиска каждого филиала. Цены по карте отмечены; цена полки и физический остаток неизвестны.')
