"""Native store suggestions with optional exact-article continuation."""
import asyncio
from collections import Counter
from urllib.parse import urlencode
import httpx
from .background_worker import BackgroundCatalogWorker, CatalogAccessBlocked, CatalogFormatError
from .budget import BudgetExceeded
from .dixy import Dixy, BASE, SUGGESTIONS, INDEX_PAGE_SIZE, article_code, matches_article, same_address
from .models import SourceResult, Store, now
from .normalize import clean, distance, number
from .transport import NetworkBlocked

SCOPE = ('Каталог сайта выбранного филиала: до четырёх поисковых подсказок за проход; '
         'дальше доступны страницы сетевого индекса с перепроверкой цены каждого артикула. '
         'Полный ассортимент и цена на кассе не подтверждены.')


def product_rows(data, query):
    rows = data.get('products')
    if (rows is None and 'products' not in data and data.get('query') == query
            and isinstance(data.get('hasCategories'), bool) and isinstance(data.get('template'), str)):
        return []
    if not isinstance(rows, list):
        raise NetworkBlocked('Неверный формат карточек Дикси')
    return [r for r in rows if isinstance(r, dict)]


def article_failure(rows, exact, candidate, store):
    if not exact:
        suffix = '-' + article_code(candidate['id'])
        return ('variant_mismatch' if any(str(row.get('url', '')).rstrip('/').endswith(suffix) for row in rows)
                else 'article_not_in_store_response')
    if len(exact) != 1:
        return 'ambiguous_card'
    row, = exact
    if not same_address((row.get('store') or {}).get('storeAddress'), store.address):
        return 'store_context_unverified'
    if row.get('hidePrice') is True:
        return 'price_hidden'
    if (number(row.get('priceSimple')) or 0) <= 0:
        return 'numeric_price_missing'
    if clean(row.get('symbol')).lower() in {'кг', 'г', 'л', 'мл'}:
        return 'weighted_price_unverified'
    return 'card_unverified'


class DixyNative(BackgroundCatalogWorker):
    id, name, worker_name = 'dixy', 'Дикси', 'dixy'

    def __init__(self, transport, target_ids=None):
        super().__init__(transport)
        self.target_ids = set(map(str, target_ids)) if target_ids is not None else None
        self.continuation_state = None
        self.price_retry_ids = None

    async def read_catalog(self, req):
        directory = await self.read({'action': 'stores'})
        rows = directory.get('items')
        if not isinstance(rows, list):
            raise NetworkBlocked('Нет официального списка магазинов')
        stores = sorted((s for r in rows if isinstance(r, dict)
                         if (s := Dixy._store(r, req)) and s.distance_m <= req.location.radius_m),
                        key=lambda s: s.distance_m)
        nearby_count = len(stores)
        target_ids = self.target_ids
        # Product replies echo only the address. Multiple native IDs at the same
        # address cannot establish which physical branch supplied a price.
        from .ranking import normalized_address
        counts = Counter(normalized_address(s.address) for s in stores)
        ambiguous = [s for s in stores if counts[normalized_address(s.address)] > 1]
        stores = [s for s in stores if counts[normalized_address(s.address)] == 1]
        if target_ids is not None:
            stores = [s for s in stores if s.id in target_ids]
            ambiguous = [s for s in ambiguous if s.id in target_ids]
        if req.dixy_store_id and not stores:
            return SourceResult(source=self.id,status='partial',error_code='store_context_unverified',
                                browser_evidence={'branches':[{'store_id':req.dixy_store_id,'state':'context_mismatch'}]})
        continuation = self.continuation_state
        if continuation:
            old = Store.model_validate(continuation['store'])
            stores = [s for s in stores if s.id == old.id and same_address(s.address, old.address)
                      and old.latitude is not None and old.longitude is not None
                      and distance(s.latitude, s.longitude, old.latitude, old.longitude) <= 30]
            if self.price_retry_ids is not None and not stores:
                return SourceResult(source=self.id,status='partial',truncated=True,
                                    error_code='store_context_unverified',
                                    message='Сохранённый адрес или координаты филиала не подтвердились.')
        discovery = None
        try:
            index = Dixy(self.t)
            offset = continuation['next_offset'] if continuation else 0
            limit = continuation['limit'] if continuation else INDEX_PAGE_SIZE
            if (continuation and len(stores)==1 and self.price_retry_ids is None
                    and getattr(self,'verify_boundary',False) and 0 < offset and continuation.get('product_ids')):
                tail = continuation['product_ids'][-min(offset, 3):]
                anchor = await index._index(req, offset-len(tail), len(tail))
                if [str(row['id']) for row in anchor['products']] != tail:
                    return SourceResult(source=self.id,status='partial',error_code='page_changed',stores=stores,
                        browser_evidence={'pagination_restart_store_id':stores[0].id})
            discovery = await index._index(req, offset, limit)
        except (httpx.HTTPError, ValueError):
            pass
        if continuation and discovery is None:
            return SourceResult(source=self.id, status='partial', truncated=True,error_code='index_unverified',
                                message='Индекс Дикси не прочитан; продолжение не подтверждено.')
        branches = [dict(store_id=s.id, address=s.address, state='not_read') for s in stores]
        offers, pagination = [], []
        price_retry = None
        deadline = asyncio.get_running_loop().time() + 55
        stop = None
        for store, branch in zip(stores[:40], branches):
            if asyncio.get_running_loop().time() >= deadline:
                stop = 'time_limit'
                break
            products, attempted = [], []
            failures = {}
            try:
                await self.read({'action': 'select', 'store_id': store.id})
                candidates = discovery['products'] if continuation else [None]
                if self.price_retry_ids is not None:
                    candidates = [row for row in candidates if str(row['id']) in self.price_retry_ids]
                for candidate in candidates:
                    query = str(candidate['id']) if candidate else req.query
                    data = await self.read({'action': 'search', 'query': query})
                    stamp = now()
                    found = product_rows(data, query)
                    if candidate:
                        exact = [r for r in found if matches_article(r, candidate)]
                        if self.price_retry_ids is not None:
                            failures[query] = article_failure(found, exact, candidate, store)
                        found = exact
                        attempted.append(query)
                        if len(found) != 1:
                            found = []
                    evidence = SUGGESTIONS + '?' + urlencode({'block': 'quickSearch', 'searchQuery': query})
                    products.extend(dict(r, _observed_at=stamp, _evidence=evidence) for r in found)
                    await asyncio.sleep(.15)
            except (NetworkBlocked, BudgetExceeded, asyncio.TimeoutError) as error:
                stop = (error.code if isinstance(error, CatalogAccessBlocked) else
                        'schema_changed' if isinstance(error, CatalogFormatError) else
                        'request_budget' if isinstance(error, BudgetExceeded) else
                        'time_limit' if isinstance(error, asyncio.TimeoutError) else 'catalog_read_failed')
                branch['state'] = 'unavailable'
            if continuation:
                found, wrong, weighted, unresolved = Dixy.article_page_offers(
                    store, req, products, attempted, note=SCOPE, exact_retry=self.price_retry_ids is not None)
            else:
                found, wrong, weighted = Dixy.parse_offers(store, req, products, note=SCOPE)
                unresolved = []
            found = [o for o in found if o.store_context_verified]
            for offer in found:
                offer.sales_channel = 'dixy_web_store'
                offer.price_context_method = 'native_store_directory_and_product_address'
                offer.evidence_urls.append(BASE + '/ajax/stores-json.php')
                # canBuy is an online cart switch, not physical inventory.
                offer.availability = 'unknown'
                offer.warnings.append('Покупка/самовывоз не проверяются; это цены адресного каталога сайта.')
            offers.extend(found)
            if products or not stop:
                branch.update(state='offers' if found else 'context_mismatch' if wrong else 'no_matches',
                              offers=len(found), observed_at=now(), rejected_contexts=wrong,
                              skipped_weighted=weighted)
            if self.price_retry_ids is not None:
                # This is a separate index walk. Skip already priced articles
                # without moving the saved catalog continuation.
                end = discovery['offset'] + len(discovery['products'])
                price_retry = {
                    'attempted_ids': attempted, 'unresolved_ids': unresolved,
                    'next_offset': discovery['offset'] if stop else end if end < discovery['total'] else None,
                    'stop_reason': stop,
                }
                if unresolved:
                    price_retry['reasons'] = dict(Counter(failures[sku] for sku in unresolved))
            elif discovery and (not stop or attempted):
                end = discovery['offset'] + len(attempted) if continuation else 0
                pagination.append(dict(source=self.id, store=store.model_dump(), query=req.query,
                    fulfillment='pickup', sales_channel='dixy_web_store', offset=discovery['offset'], limit=discovery['limit'],
                    next_offset=end if end < discovery['total'] else None,
                    total_index_hits=discovery['total'], product_ids=attempted,
                    unresolved_product_ids=unresolved, stop_reason=stop,
                    index_observed_at=discovery['observed_at'], scope='network_index_then_store_article_prices',
                    pages_read=int(bool(continuation))))
            if stop:
                break
        for s in ambiguous:
            if not continuation or s.id == continuation['store']['id']:
                branches.append(dict(store_id=s.id, address=s.address, state='context_mismatch'))
        return SourceResult(source=self.id, status='partial', read_method='native_browser',
            error_code=stop if not pagination and not price_retry else None,
            offers=offers, stores=stores, truncated=True,
            browser_evidence={'transport': 'isolated_headless_chromium_native_api', 'branches': branches,
                              'official_nearby_store_records': nearby_count,
                              'native_scope_store_ids': sorted(target_ids) if target_ids is not None else None,
                              'pagination': pagination, 'stop_reason': stop, 'failure_scope': 'branch' if stop else None,
                              'price_retry': price_retry,
                              'catalog_scope': 'suggestions_with_article_continuation'},
            message=SCOPE + f' Прочитано подключённых филиалов: {sum(b["state"] in {"offers", "no_matches"} for b in branches)} из {len(stores)}. '
                    f'В официальном локаторе записей в радиусе: {nearby_count}; остальные каталоги и дубли ещё не проверены этим способом.')
