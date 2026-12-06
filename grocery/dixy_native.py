"""Native store suggestions with optional exact-article continuation."""
import asyncio
from urllib.parse import urlencode
import httpx
from .background_worker import (BackgroundCatalogWorker, CatalogAccessBlocked, CatalogFormatError,
                                CatalogHTTPError, response_http_status)
from .budget import BudgetExceeded
from .dixy import (Dixy, BASE, SUGGESTIONS, INDEX_PAGE_SIZE, addressed_card_observations, addressed_read_state,
                   article_failure, card_store_address, matches_article, price_retry_evidence, dixy_retry_discovery,
                   dixy_unresolved_anchors,
                   read_failure_details, requested_store_missing, same_address, split_store_contexts)
from .models import SourceResult, Store, now
from .normalize import distance
from .transport import NetworkBlocked

SCOPE = ('Каталог сайта выбранного филиала: до четырёх поисковых подсказок за проход; '
         'дальше доступны страницы сетевого индекса с перепроверкой цены каждого артикула. '
         'Полный ассортимент и цена на кассе не подтверждены.')


def product_rows(data, query):
    if not isinstance(data, dict):
        raise CatalogFormatError('Неверный формат ответа Дикси')
    rows = data.get('products')
    if (rows is None and 'products' not in data and data.get('query') == query
            and isinstance(data.get('hasCategories'), bool) and isinstance(data.get('template'), str)):
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise CatalogFormatError('Неверный формат карточек Дикси')
    return rows


def native_read_failure(error, stage):
    if isinstance(error, httpx.HTTPError):
        details = read_failure_details(error, stage)
        if details.get('http_status') == 401:
            details['code'] = 'needs_login'
        return details
    code = (error.code if isinstance(error, CatalogAccessBlocked) else
            'schema_changed' if isinstance(error, (CatalogFormatError, ValueError)) else
            'request_budget' if isinstance(error, BudgetExceeded) else
            'time_limit' if isinstance(error, asyncio.TimeoutError) else 'catalog_read_failed')
    details = {'stage': stage, 'code': code}
    if isinstance(error, CatalogHTTPError) and error.http_status is not None:
        details['http_status'] = error.http_status
    return details


class DixyNative(BackgroundCatalogWorker):
    id, name, worker_name = 'dixy', 'Дикси', 'dixy'

    def __init__(self, transport, target_ids=None):
        super().__init__(transport)
        self.target_ids = set(map(str, target_ids)) if target_ids is not None else None
        self.continuation_state = None
        self.price_retry_ids = None
        self.price_retry_anchors = None

    def startup_failure_evidence(self, evidence, code, status=None):
        details = {'stage': 'startup', 'code': code}
        if (status := response_http_status(status)) is None:
            evidence.pop('http_status', None)
        else:
            details['http_status'] = evidence['http_status'] = status
        return {**evidence, 'read_failure': details}

    async def read_catalog(self, req):
        target = req.dixy_store_id
        continuation = self.continuation_state
        if target and continuation and target != str(continuation['store']['id']):
            return requested_store_missing(target, method='native_browser')
        try:
            saved_discovery = dixy_retry_discovery(self.price_retry_anchors)
        except ValueError:
            return SourceResult(source=self.id, status='partial', truncated=True, error_code='article_anchor_unverified',
                                message='Сохранённые точные артикулы Дикси не прошли проверку.')
        if saved_discovery is not None and not self.continuation_state:
            return SourceResult(source=self.id, status='partial', truncated=True, error_code='store_context_unverified',
                                message='Для повтора точных артикулов требуется сохранённый контекст филиала.')
        price_retry_mode = self.price_retry_ids is not None or saved_discovery is not None
        worker_errors = (NetworkBlocked, BudgetExceeded, asyncio.TimeoutError, BrokenPipeError,
                         ConnectionResetError, ValueError)
        try:
            directory = await self.read({'action': 'stores'})
            rows = directory.get('items')
            if not isinstance(rows, list):
                raise CatalogFormatError('Нет официального списка магазинов')
        except worker_errors as error:
            details = native_read_failure(error, 'startup')
            return SourceResult(source=self.id, status='network_blocked', read_method='access_check',
                                error_code=details['code'], truncated=True,
                                browser_evidence={'failure_scope': 'source', 'read_failure': details},
                                message='Не удалось прочитать список магазинов Дикси.')
        all_stores = sorted((s for r in rows if isinstance(r, dict) if (s := Dixy._store(r, req))),
                            key=lambda s: s.distance_m)
        nearby_count = sum(s.distance_m <= req.location.radius_m for s in all_stores)
        target_ids = self.target_ids
        if target:
            target_ids = {target} if target_ids is None else set(target_ids) & {target}
        stores, ambiguous = split_store_contexts(all_stores)
        stores = [s for s in stores if s.distance_m <= req.location.radius_m]
        ambiguous = [s for s in ambiguous if s.distance_m <= req.location.radius_m]
        if target_ids is not None:
            stores = [s for s in stores if s.id in target_ids]
            ambiguous = [s for s in ambiguous if s.id in target_ids]
        if continuation:
            old = Store.model_validate(continuation['store'])
            ambiguous = [s for s in ambiguous if s.id == old.id]
            stores = [s for s in stores if s.id == old.id and same_address(s.address, old.address)
                      and old.latitude is not None and old.longitude is not None
                      and distance(s.latitude, s.longitude, old.latitude, old.longitude) <= 30]
            if price_retry_mode and not stores:
                return SourceResult(source=self.id,status='partial',truncated=True,
                                    error_code='store_context_unverified',
                                    message='Сохранённый адрес или координаты филиала не подтвердились.')
        if not stores and ambiguous:
            return SourceResult(source=self.id, status='partial', stores=ambiguous, truncated=True,
                error_code='store_context_unverified',
                browser_evidence={'branches': [dict(store_id=s.id, address=s.address, state='context_mismatch',
                                                   sales_channel='dixy_web_store') for s in ambiguous]},
                message='Адрес карточки не различает записи филиалов в официальном локаторе.')
        if target and not stores:
            return requested_store_missing(target, method='native_browser', directory_status='read')
        discovery = saved_discovery
        read_failure = None
        try:
            index = Dixy(self.t)
            offset = continuation['next_offset'] if continuation else 0
            limit = continuation['limit'] if continuation else INDEX_PAGE_SIZE
            if (continuation and len(stores)==1 and not price_retry_mode
                    and getattr(self,'verify_boundary',False) and not await index.index_boundary_matches(req, continuation)):
                return SourceResult(source=self.id,status='partial',error_code='page_changed',stores=stores,
                    browser_evidence={'pagination_restart_store_id':stores[0].id})
            if discovery is None:
                discovery = await index._index(req, offset, limit)
        except (httpx.HTTPError, ValueError, BudgetExceeded) as error:
            read_failure = native_read_failure(error, 'index')
        if read_failure:
            code = read_failure['code']
            denied = code in {'needs_login', 'http_forbidden', 'rate_limited'}
            if target or continuation or denied or code == 'request_budget':
                return SourceResult(source=self.id, status='partial', truncated=True,
                                    error_code=code if denied or code == 'request_budget' else 'index_unverified',
                                    browser_evidence={'failure_scope': 'source' if denied else 'branch',
                                                      'read_failure': read_failure},
                                    message='Индекс Дикси не прочитан; продолжение не подтверждено.')
        read_indexed_articles = discovery is not None and (continuation is not None or target is not None)
        branches = [dict(store_id=s.id, address=s.address, state='not_read', sales_channel='dixy_web_store') for s in stores]
        offers, pagination = [], []
        catalog_price_evidence = []
        price_retry = None
        deadline = asyncio.get_running_loop().time() + 55
        stop = None
        for store, branch in zip(stores[:40], branches):
            if asyncio.get_running_loop().time() >= deadline:
                stop = 'time_limit'
                read_failure = {'stage': 'store_selection', 'code': stop}
                break
            products, attempted = [], []
            failures = {}
            candidate = None
            stage = 'store_selection'
            try:
                await self.read({'action': 'select', 'store_id': store.id})
                candidates = discovery['products'] if read_indexed_articles else [None]
                if self.price_retry_ids is not None:
                    candidates = [row for row in candidates if str(row['id']) in self.price_retry_ids]
                stage = 'article'
                for candidate in candidates:
                    query = str(candidate['id']) if candidate else req.query
                    data = await self.read({'action': 'search', 'query': query})
                    stamp = now()
                    found = product_rows(data, query)
                    if candidate:
                        exact = [r for r in found if matches_article(r, candidate)]
                        failures[query] = article_failure(found, exact, candidate, store)
                        found = exact
                        attempted.append(query)
                        if len(found) != 1:
                            found = []
                    evidence = SUGGESTIONS + '?' + urlencode({'block': 'quickSearch', 'searchQuery': query})
                    products.extend(dict(r, _observed_at=stamp, _evidence=evidence,
                                         _network_article=query if candidate else None) for r in found)
                    await asyncio.sleep(.15)
            except worker_errors as error:
                read_failure = native_read_failure(error, stage)
                if (saved_discovery is not None and stage == 'article' and candidate is not None
                        and str(candidate['id']) not in attempted
                        and read_failure['code'] in {'temporary', 'schema_changed', 'catalog_read_failed'}):
                    read_failure['article_id'] = str(candidate['id'])
                stop = read_failure['code']
                branch['state'] = 'unavailable'
            if read_indexed_articles:
                found, wrong, weighted, unresolved, categories, price_evidence = Dixy.article_page_offers(
                    store, req, products, attempted, note=SCOPE, exact_retry=price_retry_mode)
            else:
                found, wrong, weighted = Dixy.parse_offers(store, req, products, note=SCOPE)
                unresolved, categories, price_evidence = [], {}, []
            found = [o for o in found if o.store_context_verified]
            for offer in (*found, *price_evidence):
                offer.sales_channel = 'dixy_web_store'
                offer.price_context_method = 'native_store_directory_and_product_address'
                offer.evidence_urls.append(BASE + '/ajax/stores-json.php')
                offer.warnings.append('Покупка/самовывоз не проверяются; это цены адресного каталога сайта.')
            offers.extend(found)
            catalog_price_evidence.extend(price_evidence)
            cards = addressed_card_observations(store, products) if read_indexed_articles else {}
            if read_indexed_articles:
                branch.update(state=addressed_read_state(found or price_evidence,cards,wrong,stop),
                              offers=len(found), observed_at=now(), rejected_contexts=wrong, skipped_weighted=weighted)
            elif products or not stop:
                addressed = sum(same_address(card_store_address(row),store.address) for row in products)
                state = (addressed_read_state(found,bool(addressed),len(products)-addressed,stop)
                         if products else 'no_matches')
                branch.update(state=state, offers=len(found), observed_at=now(), rejected_contexts=wrong,
                              skipped_weighted=weighted, suggestions_returned=len(products),
                              suggestions_confirmed_for_store=addressed)
            if price_retry_mode:
                # This is a separate index walk. Skip already priced articles
                # without moving the saved catalog continuation.
                price_retry = price_retry_evidence(discovery, attempted, unresolved, failures, stop,
                    card_observations=cards)
                if stop:
                    price_retry['read_failure'] = read_failure
            elif discovery and (not stop or attempted):
                end = discovery['offset'] + len(attempted) if read_indexed_articles else 0
                pagination.append(dict(source=self.id, store=store.model_dump(), query=req.query,
                    fulfillment='pickup', sales_channel='dixy_web_store', offset=discovery['offset'], limit=discovery['limit'],
                    next_offset=end if end < discovery['total'] else None,
                    total_index_hits=discovery['total'], product_ids=attempted,
                    unresolved_product_ids=unresolved, sku_categories=categories,
                    dixy_card_observations=cards,
                    dixy_article_anchors=dixy_unresolved_anchors(discovery, attempted, unresolved),
                    unresolved_reasons={sku:failures[sku] for sku in unresolved}, stop_reason=stop,
                    index_observed_at=discovery['observed_at'], scope='network_index_then_store_article_prices',
                    pages_read=int(read_indexed_articles and (bool(attempted) or discovery['total'] == 0))))
                if stop:
                    pagination[-1]['read_failure'] = read_failure
            if stop:
                break
        for s in ambiguous:
            if not continuation or s.id == continuation['store']['id']:
                branches.append(dict(store_id=s.id, address=s.address, state='context_mismatch'))
        return SourceResult(source=self.id, status='partial', read_method='native_browser',
            error_code=stop if not pagination and not price_retry else None,
            offers=offers, catalog_price_evidence=catalog_price_evidence,
            stores=stores, truncated=True,
            browser_evidence={'transport': 'isolated_headless_chromium_native_api', 'branches': branches,
                              'official_nearby_store_records': nearby_count,
                              'native_scope_store_ids': sorted(target_ids) if target_ids is not None else None,
                              'pagination': pagination, 'stop_reason': stop, 'failure_scope': 'branch' if stop else None,
                              'price_retry': price_retry, **({'read_failure': read_failure} if read_failure else {}),
                              'catalog_scope': 'saved_articles_with_store_prices' if saved_discovery is not None
                              else 'network_index_with_store_prices' if read_indexed_articles
                              else 'suggestions_with_article_continuation'},
            message=SCOPE + f' Прочитано подключённых филиалов: {sum(b["state"] in {"offers", "no_matches"} for b in branches)} из {len(stores)}. '
                    f'В официальном локаторе записей в радиусе: {nearby_count}; остальные каталоги и дубли ещё не проверены этим способом.')
