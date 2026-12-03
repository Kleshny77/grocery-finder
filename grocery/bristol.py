"""Branch-scoped Bristol catalogs; hidden/range prices never become offers."""
import math
import time

from .background_worker import BackgroundCatalogWorker
from .budget import BudgetExceeded, current_budget
from .models import Offer, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import relevance
from .transport import NetworkBlocked


def exact_price(product):
    prices = product.get('prices') or {}
    if not isinstance(prices, dict):
        return None
    kind = prices.get('type')
    # "ВАУ" / "до ..." is not a disclosed fixed shelf price.
    if kind in {'one_price_yellow_to', 'one_price_white_to'}:
        return None
    regular = number(prices.get('regular_price'))
    promo = number(prices.get('promo_price'))
    if kind in {'promo_one_price_yellow', 'two_prices_yellow'} and promo and promo > 0:
        return promo
    return regular if regular and regular > 0 else None


def product_offer(product, store, shop_id, endpoint='products/search'):
    price = exact_price(product)
    if price is None or product.get('sale_permission') is False or product.get('id') is None:
        return None
    return finalize_offer(Offer(id=str(product['id']), catalog_product_id=str(product['id']), source='bristol',
        name=clean(product.get('name')), price_rub=price,
        regular_price_rub=number((product.get('prices') or {}).get('regular_price')),
        url='https://bristol.ru/product/' + str(product['id']), store=store,
        store_context_verified=True, fulfillment='pickup', observed_at=now(), availability='unknown', stock=None,
        evidence_urls=['https://api.mobile.bristol.ru/api/v2/shops/' + str(shop_id),
            'https://api.mobile.bristol.ru/api/v3/' + endpoint + '?shop_number=' + store.id],
        warnings=['Цена опубликована для выбранного филиала. КБЖУ и точный физический остаток неизвестны.']))


class Bristol(BackgroundCatalogWorker):
    id, name, worker_name = 'bristol', 'Бристоль', 'bristol'

    async def api(self, path, **params):
        return await self.read({'path':path, 'params':params})

    async def nearby(self, req):
        lat, lon, radius = req.location.latitude, req.location.longitude, req.location.radius_m
        dy = radius / 111000
        dx = dy / math.cos(math.radians(lat))
        mapped = await self.api('/api/v3/shops/by_square', **{
            'bottom_left[lat]':lat-dy, 'bottom_left[lon]':lon-dx,
            'top_right[lat]':lat+dy, 'top_right[lon]':lon+dx, 'limit':20})
        selected = []
        for raw in mapped.get('shops') or []:
            slat, slon = number(raw.get('lat')), number(raw.get('lon'))
            if slat is None or slon is None or raw.get('store_status') != 'opened':
                continue
            meters = distance(lat, lon, slat, slon)
            if meters > radius or not raw.get('number') or not raw.get('name'):
                continue
            store = Store(id=str(raw['number']), name=self.name, address=clean(raw['name']),
                latitude=slat, longitude=slon, distance_m=meters)
            selected.append((store, raw))
        return sorted(selected, key=lambda pair: (pair[0].distance_m, pair[0].id))

    async def read_catalog(self, req):
        stores, offers, failed, hidden, branches = [], [], [], 0, []
        observed = now()
        budget_stopped = False
        for store, raw in await self.nearby(req):
            if budget_stopped:
                branches.append(dict(store_id=store.id, address=store.address, state='not_checked',
                                     stop_reason='request_budget'))
                continue
            seen, matched, total, pages = set(), [], None, 0
            try:
                card = await self.api('/api/v2/shops/' + str(raw['id']))
                shop = card.get('shop') or {}
                if str(shop.get('number')) != store.id:
                    failed.append(store.id)
                    branches.append(dict(store_id=store.id, address=store.address, state='unavailable'))
                    continue
                stores.append(store)
                complete, stop = False, 'page_limit'
                # Native page size; bounded even when most rows hide prices or
                # do not match. One search must not walk an unlimited catalog.
                for page in range(1, 6):
                    data = await self.api('/api/v3/products/search', shop_number=store.id,
                        community_id=raw.get('community_id'), query=req.query, page=page,
                        count=24, products_without_shop=False)
                    pages += 1
                    rows = data.get('promo_products')
                    if not isinstance(rows, list):
                        raise NetworkBlocked('В ответе нет списка товаров.')
                    reported = number(data.get('products_count'))
                    if total is not None and reported != total:
                        stop = 'changed_total'
                        break
                    total = reported
                    ids = [str(p.get('id')) for p in rows if p.get('id') is not None]
                    if len(ids) != len(rows) or len(set(ids)) != len(ids) or seen.intersection(ids):
                        stop = 'overlapping_page'
                        break
                    seen.update(ids)
                    for product in rows:
                        price = exact_price(product)
                        if price is None:
                            hidden += 1
                            continue
                        if product.get('sale_permission') is False:
                            continue
                        offer = product_offer(product, store, raw['id'])
                        if relevance(offer, req) and len(matched) < req.per_source_limit:
                            matched.append(offer)
                            offers.append(offer)
                    if total is not None and len(seen) == total:
                        complete, stop = True, 'end'
                        break
                    if len(rows) < 24:
                        complete = total is None
                        stop = 'end' if complete else 'short_page'
                        break
                    if len(matched) >= req.per_source_limit:
                        stop = 'offer_limit'
                        break
                branches.append(dict(store_id=store.id, address=store.address,
                    state='offers' if matched else 'no_matches', matched=len(matched),
                    search_pages=pages, search_rows=len(seen), search_total=total,
                    search_complete=complete, stop_reason=stop))
            except BudgetExceeded:
                budget_stopped = True
                branches.append(dict(store_id=store.id, address=store.address,
                    state='offers' if matched else 'not_checked', matched=len(matched),
                    search_pages=pages, search_rows=len(seen), search_total=total,
                    search_complete=False, stop_reason='request_budget'))
            except NetworkBlocked:
                failed.append(store.id)
                branches.append(dict(store_id=store.id, address=store.address, state='unavailable'))
        return SourceResult(source=self.id, status='error' if failed and not stores else 'partial' if failed or not offers or budget_stopped else 'ok',
            error_code='request_budget' if budget_stopped else None,
            offers=offers, stores=stores, observed_at=observed, read_method='native_browser', truncated=True,
            browser_evidence={'transport':'headless_camoufox_api','failed_stores':failed,
                'hidden_price_count':hidden, 'branches':branches},
            message=f'Прямой каталог Бристоля: {len(stores)} точек в радиусе. До 5 страниц поиска каждого магазина, по 24 товара. '
                    f'Цены «до» и скрытые цены исключены ({hidden}); КБЖУ и точный остаток неизвестны.'
                    + (f' Не прочитано филиалов: {len(failed)}.' if failed else ''))


class BristolPromotions(Bristol):
    """Native food/household promotion feeds, one windowless session per job."""
    async def search(self, req):
        self.deadline = time.monotonic() + max(1, req.budget_seconds - 20)
        return await super().search(req)

    async def read_catalog(self, req):
        deadline = getattr(self, 'deadline', time.monotonic() + req.budget_seconds - 20)
        candidates = [(s, r) for s, r in await self.nearby(req) if not req.store_ids or s.id in req.store_ids]
        data = await self.api('/api/v2/promo/catalog/categories')
        categories = [c for c in data.get('promo_categories', [])
                      if c.get('name') in {'Продукты и напитки', 'Промтовары'} and c.get('id') is not None]
        if len(categories) != 2 or len({c['id'] for c in categories}) != 2 or {c['name'] for c in categories} != {'Продукты и напитки', 'Промтовары'}:
            raise NetworkBlocked('Категории каталога изменились.')
        offers, checks = [], []
        next_store, stop = req.store_offset, None
        for index, (store, raw) in enumerate(candidates[req.store_offset:req.store_offset + req.max_stores], req.store_offset):
            check = dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                         sales_channel='direct', state='unavailable', observed_at=now())
            feeds, branch_offers = [], {}
            try:
                card = await self.api('/api/v2/shops/' + str(raw['id']))
                if str((card.get('shop') or {}).get('number')) != store.id:
                    raise NetworkBlocked('Выбран другой филиал.')
                for category in categories:
                    seen, pages, hidden, reason, ended = set(), 0, 0, 'page_limit', False
                    page = req.page_offset // 24 + 1
                    for page in range(page, page + req.max_pages):
                        budget = current_budget.get()
                        if time.monotonic() >= deadline or budget and budget.used >= budget.limit:
                            reason, stop = 'budget', 'budget'
                            break
                        result = await self.api('/api/v3/products', shop_number=store.id,
                            community_id=raw.get('community_id'), category_id=category['id'], page=page,
                            count=24, promo=True, remnants_in_shop='В наличии')
                        rows = result.get('promo_products')
                        if result.get('category_name') != category['name'] or not isinstance(rows, list):
                            raise NetworkBlocked('Категория ответа не совпадает с выбранной.')
                        pages += 1
                        ids = [str(p.get('id')) for p in rows if p.get('id') is not None]
                        if len(ids) != len(rows) or len(set(ids)) != len(ids) or seen.intersection(ids):
                            reason = 'overlapping_page'
                            break
                        seen.update(ids)
                        for product in rows:
                            offer = product_offer(product, store, raw['id'], 'products')
                            if offer:
                                branch_offers[offer.id] = offer
                            else:
                                hidden += 1
                        if len(rows) < 24:
                            reason, ended = 'end', True
                            break
                    feeds.append(dict(category_id=category['id'], category_name=category['name'],
                        pages_read=pages, unique_rows=len(seen), hidden_rows=hidden,
                        complete=ended and req.page_offset == 0, reached_end=ended,
                        next_offset=None if ended else req.page_offset + len(seen),
                        stop_reason=reason))
                    if stop:
                        break
                check['state'] = 'offers' if branch_offers else 'no_matches'
            except (NetworkBlocked, BudgetExceeded) as error:
                check['error'] = type(error).__name__
                stop = 'budget' if isinstance(error, BudgetExceeded) else stop
            offers.extend(branch_offers.values())
            # An error is not an empty feed. Preserve partial prices and the
            # uncompleted category explicitly; never mark those feeds complete.
            incomplete = [f['next_offset'] for f in feeds if f['next_offset'] is not None]
            all_ended = len(feeds) == len(categories) and all(f['reached_end'] for f in feeds) and not check.get('error')
            check['scan'] = dict(kind='published_promotions', categories=feeds,
                complete=all_ended and req.page_offset == 0,
                pages_read=sum(f['pages_read'] for f in feeds), unique_rows=sum(f['unique_rows'] for f in feeds),
                total_reported=None, payable_offers=len(branch_offers), future_rows=0,
                from_offset=req.page_offset, next_offset=None if all_ended else min(incomplete, default=req.page_offset),
                stop_reason=None if all_ended else stop or check.get('error') or
                    next((f['stop_reason'] for f in feeds if not f['reached_end']), 'not_checked'), excludes_alcohol=True)
            checks.append(check)
            next_store = index + 1
            if stop:
                break
        for store, _ in candidates[next_store:]:
            checks.append(dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                sales_channel='direct', state='not_checked', observed_at=now()))
        return SourceResult(source=self.id, status='partial', offers=offers, stores=[s for s, _ in candidates],
            observed_at=now(), read_method='native_browser', truncated=True,
            browser_evidence={'transport':'headless_camoufox_api', 'scope':'published_promotions',
                'branches':checks, 'known_branches':len(candidates), 'stop_reason':stop,
                'next_store_offset':next_store if next_store < len(candidates) else None},
            message='Адресные акции Бристоля: продукты, напитки и промтовары. Скрытые цены исключены. '
                    'Это не полный ассортимент; КБЖУ и физические остатки неизвестны.')
