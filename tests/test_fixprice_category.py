"""Published food categories over the existing exact-store HTTP fixture."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import BudgetClient
from grocery.catalog_progress import CatalogProgress, fixprice_listing_evidence
from grocery.catalog_queue import cursor_position, fixprice_published_category
from grocery.engine import Engine
from grocery.fixprice import FixPriceNative
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key
from grocery.shopping_api import install
from tests.test_amwine_resume import stored_prices
from tests.test_fixprice_resume import FixPriceAPI, continue_saved_search


CATEGORY = 'produkty-i-napitki/molochnye-produkty'
SWEETS = 'produkty-i-napitki/konditerskie-izdeliya'
SCOPE = 'published_product_category'


class FixPriceCategoryAPI(FixPriceAPI):
    def __init__(self, category=CATEGORY, category_id=2005, title='Молочные продукты'):
        super().__init__()
        self.category, self.category_id, self.title = category, category_id, title
        self.menu_reads = 0
        self.keyword_calls = []
        self.menu_transform = lambda rows: rows
        self.empty = False

    def product(self, ident, price, **options):
        options.setdefault('name', f'Йогурт Марка {ident} 200 г')
        if ident == 3:
            options.setdefault('variant', 33)
        row = FixPriceAPI.product(ident, price, **options)
        row.update(category={'id': self.category_id, 'parentCategory': {'id': 2004}},
                   url=f'{self.category}/p-{ident}-test')
        if ident == 2:
            # The leaf endpoint also publishes nominal food-root records.
            row.update(category={'id': 2004, 'parentCategory': None}, url='produkty-i-napitki/p-2-test')
        if ident == 4:
            row.update(category={'id': 2528, 'parentCategory': None}, url='spets-tsena-po-karte/p-4-test',
                       specialPrice={'price': '50'})
        row['inStock'] = 0 if ident == 3 else None if ident == 12 else 100
        if ident != 3:
            row['adult'] = ident == 1
        return row

    def client(self):
        # Reuse the existing mocked store/auth/card protocol; this client never sends requests.
        bootstrap = super().client()._transport.handler

        def handle(request):
            path = request.url.path.removeprefix('/buyer/v1')
            if path == '/product/search':
                self.keyword_calls.append(path)
                raise AssertionError('A category must never fall back to keyword search')
            if path not in ('/category/menu', '/product/in/' + self.category):
                return bootstrap(request)
            assert request.headers['x-pfm'] == self.store['pfm']
            assert request.headers['x-delivery-type'] == 'store:' + self.store['pfm']
            assert request.headers['X-Key'] == 'fixture-disposable'
            if path == '/category/menu':
                assert request.method == 'GET'
                self.menu_reads += 1
                menu = [{
                    'id': 2004, 'alias': 'produkty-i-napitki', 'title': 'Продукты и напитки', 'items': [{
                        'id': self.category_id + 1 if self.failure == 'menu-category' else self.category_id,
                        'alias': self.category.rsplit('/', 1)[-1], 'title': self.title, 'url': self.category,
                        'adult': False,
                    }],
                }]
                return httpx.Response(200, json=self.menu_transform(menu))
            assert request.method == 'POST'
            assert request.url.params['sort'] == 'min' and request.url.params['limit'] == '10'
            body = json.loads(request.content)
            assert body == {'category': self.category, 'brand': [], 'badge': [], 'price': [],
                            'isDividedPrice': False, 'isSpecialPrice': False}
            page = int(request.url.params['page'])
            self.pages.append(page)
            assert page in (1, 2)
            if self.empty:
                return httpx.Response(200,headers={'x-count':'0'},json=[])
            if page == 1:
                rows = [self.product(1, 299 if self.resumed else 29, variant=11),
                        self.product(1, 399 if self.resumed else 39, variant=12),
                        self.product(2, 45), self.product(3, 0), *[self.product(i, 50+i) for i in range(4, 10)]]
            else:
                rows = [self.product(i, 75+i) for i in range(10, 13)]
            if self.failure == 'first-category' or page == 2 and self.failure == 'row-category':
                rows[0]['category'] = {'id': 2006, 'parentCategory': {'id': 2004}}
            return httpx.Response(200, headers={'x-count': '13'}, json=rows)

        return BudgetClient(transport=httpx.MockTransport(handle))


def category_request(query='категория молочных продуктов'):
    return SearchRequest(query=query, sources=['fixprice'], per_source_limit=10,
        location={'source': 'test', 'address': 'Москва, Тестовая улица, 1',
                  'latitude': 55.8, 'longitude': 37.75, 'radius_m': 200})


def use_fixture(monkeypatch, api):
    initialize = FixPriceNative.__init__
    def factory(self, client_factory=None):
        initialize(self, client_factory or api.client)
    monkeypatch.setattr(FixPriceNative, '__init__', factory)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'row-category', 'menu-category'],
                         ids=['verified', 'foreign-leaf', 'changed-menu'])
async def test_fixprice_category_reopens_exact_branch_pages_without_keyword_fallback(tmp_path, monkeypatch, failure):
    api = FixPriceCategoryAPI()
    use_fixture(monkeypatch, api)
    clock = datetime.now(timezone.utc)
    first_stamp, next_stamp = (clock-timedelta(seconds=30)).isoformat(), clock.isoformat()
    monkeypatch.setattr('grocery.fixprice.now', lambda: next_stamp if api.resumed else first_stamp)
    initial = Engine(tmp_path)
    try:
        response = await initial.search(category_request())
        first, = initial._get_snapshot(response['search_id']).results
        assert api.pages == [1] and api.menu_reads == 1 and not api.keyword_calls
        priced = {offer.id: offer for offer in first.catalog_price_evidence}
        assert set(priced) == {'1:11', '1:12', '2', *map(str, range(4, 10))}
        assert {offer.id for offer in first.offers} == set(priced)
        assert priced['1:11'].catalog_product_id == priced['1:12'].catalog_product_id == '1'
        assert key(priced['1:11']) != key(priced['1:12'])
        assert priced['1:11'].price_rub == 29 and priced['1:12'].price_rub == 39
        assert priced['2'].metrics['catalog_read']['native_category_id'] == 2004
        assert priced['4'].metrics['catalog_read']['native_category_id'] == 2528
        assert priced['4'].price_rub == 54 and not priced['4'].requires_loyalty
        assert all(offer.store.id == '736' and offer.store_context_verified and offer.stock is None
                   and offer.availability == 'unknown' and offer.observed_at == first_stamp for offer in priced.values())
        original_prices = sorted((key(offer), first_stamp, offer.price_rub) for offer in priced.values())
        assert stored_prices(initial) == original_prices
        saved, = initial.catalog_queue.rows()
        state = saved['state']
        assert state['scope'] == SCOPE and state['fp_category'] == CATEGORY and state['fp_category_id'] == 2005
        assert state['fp_pfm'] == 'A2658' and state['fp_next_page'] == 2
        assert cursor_position(state, following=True) == 10 and saved['status'] == 'pending'
        assert len(saved['seen_ids']) == 10 and not saved['full_assortment_verified']
    finally:
        await initial.transport.close()

    api.resumed, api.failure = True, failure
    api.pages.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_saved_search(reopened, saved)
        current = reopened.catalog_queue.get(saved['id'])
        assert not api.keyword_calls and api.menu_reads == 2
        assert current['state']['scope'] == SCOPE and not current['full_assortment_verified']
        assert [row for row in stored_prices(reopened) if row[1] == first_stamp] == original_prices
        if failure:
            assert api.pages == ([] if failure == 'menu-category' else [1, 2])
            assert result['pages_read'] == 0 and current['last_error']
            assert cursor_position(current['state'], following=True) == 10
            assert current['seen_ids'] == saved['seen_ids'] and stored_prices(reopened) == original_prices
        else:
            assert api.pages == [1, 2] and result['continuation']['pages_read'] == 1
            assert current['status'] == 'complete' and cursor_position(current['state'], following=True) is None
            assert len(current['seen_ids']) == 13
            assert sorted(price for _, stamp, price in stored_prices(reopened) if stamp == next_stamp) == [85, 86, 87]
            depth, = [row for row in CatalogProgress(tmp_path).rows() if row['source'] == 'fixprice']
            assert depth['scope'] == SCOPE and depth['complete'] and depth['unique_products_read'] == 13
            assert depth['categories'] == [{'category_id': '2005', 'observed_unique_skus': 13, 'expected_skus': None}]
            assert depth['sku_price_observations']['with_saved_price_evidence'] == 12
            assert not depth['full_assortment_verified']
            observed = depth['card_observations']
            assert observed['checked_for_availability'] == 13 and observed['seller_in_stock'] == 2
            assert observed['seller_out_of_stock'] == 0 and observed['seller_unknown'] == 11
            assert observed['with_catalog_quantity'] == 3 and observed['zero_catalog_quantity'] == 1
            assert observed['other_card_categories'] == 2
            assert observed['physical_stock_verified'] is False
            listing = CatalogProgress(tmp_path).fixprice_menu_progress('736')['listing_evidence']
            assert listing['unique_listing_keys'] == 13 and listing['products'] == 12
            assert listing['keys_with_price'] == 12 and listing['keys_with_pickup_quantity'] == 3
            assert listing['products_with_unread_listed_variants'] == 2
            assert listing['products_with_unknown_variant_count'] == 10
            assert listing['keys_with_age_marker_reported'] == 12 and listing['keys_marked_age_restricted'] == 2
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
async def test_fixprice_category_rejects_foreign_leaf_on_first_page(tmp_path, monkeypatch):
    api = FixPriceCategoryAPI()
    api.failure = 'first-category'
    use_fixture(monkeypatch, api)
    engine = Engine(tmp_path)
    try:
        response = await engine.search(category_request())
        result, = engine._get_snapshot(response['search_id']).results
        assert api.pages == [1] and not api.keyword_calls
        assert result.error_code == 'category_context_unverified' and not result.offers
        assert not result.catalog_price_evidence and not stored_prices(engine)
        assert all(cursor_position(row['state'], following=True) in (0, None) for row in engine.catalog_queue.rows())
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('query', ['категория кондитерских изделий',
                                 'категория konditerskie-izdeliya',
                                 'категория Кондитерские изделия'])
async def test_fixprice_category_resolves_official_food_title_and_slug(tmp_path, monkeypatch, query):
    api = FixPriceCategoryAPI(SWEETS, 2020, 'Кондитерские изделия')
    use_fixture(monkeypatch, api)
    initial = Engine(tmp_path)
    try:
        response = await initial.search(category_request(query))
        source, = initial._get_snapshot(response['search_id']).results
        saved, = initial.catalog_queue.rows()
        assert api.pages == [1] and api.menu_reads == 1 and not api.keyword_calls
        checkpoint, = source.browser_evidence['pagination']
        assert checkpoint['scope'] == SCOPE
        assert saved['state']['query'] == query and saved['state']['scope'] == SCOPE
        assert saved['state']['fp_category'] == SWEETS and saved['state']['fp_category_id'] == 2020
        assert saved['state']['fp_next_page'] == 2 and cursor_position(saved['state'], following=True) == 10
        assert len(source.offers) == 9
        for offer in source.catalog_price_evidence:
            assert offer.metrics['catalog_read']['category_path'] == SWEETS
            assert offer.metrics['catalog_read']['category_id'] == 2020
    finally:
        await initial.transport.close()
    if query != 'категория Кондитерские изделия':
        return
    api.resumed = True
    api.pages.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_saved_search(reopened, saved)
        current = reopened.catalog_queue.get(saved['id'])
        assert result['continuation']['pages_read'] == 1 and api.pages == [1, 2]
        assert current['status'] == 'complete' and len(current['seen_ids']) == 13
        depth, = CatalogProgress(tmp_path).rows()
        assert depth['scope'] == SCOPE and not depth['full_assortment_verified']
        assert depth['categories'] == [{'category_id': '2020', 'observed_unique_skus': 13, 'expected_skus': None}]
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', ['id', 'url', 'siblings'])
async def test_fixprice_dynamic_category_revalidates_menu_identity_after_reopen(tmp_path, monkeypatch, changed):
    api = FixPriceCategoryAPI(SWEETS, 2020, 'Кондитерские изделия')
    use_fixture(monkeypatch, api)
    initial = Engine(tmp_path)
    try:
        await initial.search(category_request('категория konditerskie-izdeliya'))
        saved, = initial.catalog_queue.rows()
        prices = stored_prices(initial)
    finally:
        await initial.transport.close()
    def alter_menu(menu):
        if changed=='siblings':
            menu[0]['items'].append({'id':2021,'title':'Выпечка','url':'produkty-i-napitki/khleb'})
        else:
            menu[0]['items'][0][changed] = 2021 if changed == 'id' else 'produkty-i-napitki/drugie-sladosti'
        return menu
    api.menu_transform = alter_menu
    api.resumed = True
    api.pages.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_saved_search(reopened, saved)
        current = reopened.catalog_queue.get(saved['id'])
        assert result['pages_read'] == 0 and not api.pages and not api.keyword_calls
        if changed=='siblings':
            assert result['status']=='index_restarted' and not current['seen_ids']
            assert cursor_position(current['state'],following=True)==0
        else:
            assert current['last_error'] and current['seen_ids'] == saved['seen_ids']
            assert cursor_position(current['state'], following=True) == 10
        assert current['state']['fp_category'] == SWEETS and current['state']['fp_category_id'] == 2020
        assert stored_prices(reopened) == prices
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unsupported', 'ambiguous', 'foreign', 'adult', 'conflicting-id'])
async def test_fixprice_category_never_falls_back_to_keyword_for_unverified_menu(tmp_path, monkeypatch, case):
    api = FixPriceCategoryAPI(SWEETS, 2020, 'Кондитерские изделия')
    query = 'категория отсутствующего раздела' if case == 'unsupported' else 'категория Кондитерские изделия'
    def alter_menu(menu):
        if case == 'ambiguous':
            menu[0]['items'].append({'id': 2021, 'title': 'Кондитерские изделия',
                                    'alias': 'drugie-sladosti', 'url': 'produkty-i-napitki/drugie-sladosti',
                                    'adult': False})
        elif case == 'foreign':
            menu[0]['items'][0]['url'] = 'bytovaya-himiya/konditerskie-izdeliya'
        elif case == 'adult':
            menu[0]['items'][0]['adult'] = True
        elif case == 'conflicting-id':
            menu[0]['items'].append({'id': 2020, 'title': 'Другие сладости',
                                    'alias': 'drugie-sladosti', 'url': 'produkty-i-napitki/drugie-sladosti',
                                    'adult': False})
        return menu
    api.menu_transform = alter_menu
    use_fixture(monkeypatch, api)
    engine = Engine(tmp_path)
    try:
        response = await engine.search(category_request(query))
        source, = engine._get_snapshot(response['search_id']).results
        assert api.menu_reads == 1 and not api.pages and not api.keyword_calls
        assert source.status == 'error' and source.error_code
        assert not source.offers and not source.catalog_price_evidence and not stored_prices(engine)
        assert all(not row['seen_ids'] and cursor_position(row['state'], following=True) in (0, None)
                   for row in engine.catalog_queue.rows())
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_fixprice_menu_counts_an_empty_category_once_across_query_aliases(tmp_path, monkeypatch):
    api = FixPriceCategoryAPI(SWEETS, 2020, 'Кондитерские изделия')
    api.empty = True

    def add_sibling(menu):
        menu[0]['items'].append({'id':2014,'title':'Бакалея','url':'produkty-i-napitki/bakaleya'})
        return menu

    api.menu_transform = add_sibling
    use_fixture(monkeypatch,api)
    engine = Engine(tmp_path)
    jobs = SearchJobs(engine.search)
    app = FastAPI()
    install(app,engine,jobs)
    try:
        for query in ('категория Кондитерские изделия','категория '+SWEETS):
            await engine.search(category_request(query))
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            response = (await client.get('/api/catalog-progress',params={'fixprice_store_id':'736'})).raise_for_status().json()
        assert api.pages==[1,1] and not api.keyword_calls
        assert len(response['passes'])==2
        assert all(row['complete'] and row['unique_products_read']==0 and row['published_category']['category_id']==2020
                   for row in response['passes'])
        menu = response['fixprice_menu']
        assert menu['declared_leaf_count']==2 and menu['completed_leaf_count']==1
        assert menu['completed_leaf_ids']==[2020] and not menu['full_assortment_verified']
        assert [leaf['id'] for leaf in menu['remaining_leaves']]==[2014]
        assert menu['listing_evidence']['unique_listing_keys']==0
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()


def test_fixprice_listing_evidence_counts_shared_keys_once_and_reports_conflicts():
    first = {
        'ids': ['1:10', '2:20'],
        'sku_card_observations': {
            '1:10': {'declared_variant_count': 2, 'catalog_quantity': 5, 'publisher_age_marker': True},
            '2:20': {'declared_variant_count': 1},
        },
        'sku_prices': {'1:10': {}},
    }
    second = {
        'ids': ['1:10', '1:11', '2:21'],
        'sku_card_observations': {
            '1:10': {'declared_variant_count': 2, 'catalog_quantity': 5, 'publisher_age_marker': False},
            '1:11': {'declared_variant_count': 2},
            '2:21': {'declared_variant_count': 2},
        },
        'sku_prices': {'1:10': {}},
    }
    result = fixprice_listing_evidence([first, second])
    assert result['rows_across_completed_leaves'] == 5 and result['unique_listing_keys'] == 4
    assert result['keys_with_price'] == result['keys_with_pickup_quantity'] == 1
    assert result['products_matching_listed_variant_count'] == 1
    assert result['products_with_inconsistent_variant_count'] == 1
    assert result['keys_with_age_marker_reported'] == result['keys_with_conflicting_age_markers'] == 1
    assert result['keys_marked_age_restricted'] == 0


@pytest.mark.asyncio
async def test_fixprice_legacy_category_can_resume_without_crediting_unverified_menu_prefix(tmp_path, monkeypatch):
    api = FixPriceCategoryAPI()
    use_fixture(monkeypatch,api)
    request = category_request()
    source = await FixPriceNative().search(request)
    old_state, = source.browser_evidence['pagination']
    old_state.pop('fp_menu')
    old_state.pop('fp_category_parent_id')
    engine = Engine(tmp_path)
    try:
        engine._save_snapshot(request,[source])
        saved, = engine.catalog_queue.rows()
        api.resumed = True
        api.pages.clear()
        result = await continue_saved_search(engine,saved)
        complete = engine.catalog_queue.get(saved['id'])
        row, = CatalogProgress(tmp_path).rows()
        menu = CatalogProgress(tmp_path).fixprice_menu_progress('736')
        assert api.pages==[1,2] and result['continuation']['pages_read']==1
        assert complete['status']=='complete' and row['unique_products_read']==13
        assert not row['published_category']['menu_verified_from_start']
        assert menu['declared_leaf_count']==1 and menu['completed_leaf_count']==0
    finally:
        await engine.transport.close()


FOOD_ROOT = 'produkty-i-napitki'
FOOD_ROOT_ID = 2004
FOOD_LEAF_IDS = [2005, 2006, 2007, 2008, 2009, 2014, 2020, 2021, 2025,
                 2038, 2209, 2796, 2806, 2807, 2858, 2944, 2945]


class FixPriceFoodRootAPI(FixPriceCategoryAPI):
    """The root is a separate native listing, never an eighteenth menu leaf."""

    def __init__(self):
        super().__init__(FOOD_ROOT, FOOD_ROOT_ID, 'Продукты и напитки')
        self.menu_transform = self.root_menu

    @staticmethod
    def root_menu(menu):
        menu[0]['items'] = [
            {'id': ident, 'title': 'Молочные продукты' if ident == 2005 else f'Раздел {ident}',
             'url': CATEGORY if ident == 2005 else f'{FOOD_ROOT}/section-{ident}', 'adult': False}
            for ident in FOOD_LEAF_IDS
        ]
        return menu

    def product(self, ident, price, **options):
        row = super().product(ident, price, **options)
        if ident not in (2, 4):
            row.update(category={'id': 2005, 'parentCategory': {'id': FOOD_ROOT_ID}},
                       url=f'{CATEGORY}/p-{ident}-test')
        return row

    def client(self):
        client = super().client()
        original = client._transport.handler

        def handle(request):
            path = request.url.path.removeprefix('/buyer/v1')
            if self.resumed and self.failure == 'store-context' and path == '/store/736':
                return httpx.Response(200, json={**self.store, 'pfm': 'OTHER-PFM'})
            response = original(request)
            if path != '/product/in/' + FOOD_ROOT:
                return response
            rows = response.json()
            page = int(request.url.params['page'])
            if self.failure == 'root-parent':
                rows[2]['category']['parentCategory'] = {'id': FOOD_ROOT_ID}
            elif self.failure == 'foreign-leaf':
                rows[0]['category'] = {'id': 9999, 'parentCategory': {'id': FOOD_ROOT_ID}}
            elif self.resumed and page == 1 and (self.failure == 'boundary'
                    or self.failure == 'head' and 2 in self.pages):
                rows[0], rows[1] = rows[1], rows[0]
            total = '14' if self.resumed and self.failure == 'count' and page == 2 else '13'
            return httpx.Response(200, headers={'x-count': total}, json=rows)

        client._transport = httpx.MockTransport(handle)
        return client


async def food_root_progress(engine):
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            data = (await client.get('/api/catalog-progress', params={'fixprice_store_id': '736'})).raise_for_status().json()
        return data['fixprice_menu']
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('query', ['категория produkty-i-napitki', 'категория Продукты и напитки'])
async def test_fixprice_food_root_resumes_separately_from_seventeen_menu_leaves(tmp_path, monkeypatch, query):
    api = FixPriceFoodRootAPI()
    use_fixture(monkeypatch, api)
    clock = datetime.now(timezone.utc)
    first_stamp, resumed_stamp = (clock - timedelta(seconds=30)).isoformat(), clock.isoformat()
    monkeypatch.setattr('grocery.fixprice.now', lambda: resumed_stamp if api.resumed else first_stamp)
    initial = Engine(tmp_path)
    try:
        response = await initial.search(category_request(query))
        source, = initial._get_snapshot(response['search_id']).results
        saved, = initial.catalog_queue.rows()
        state = saved['state']
        assert api.pages == [1] and not api.keyword_calls
        assert state['scope'] == SCOPE and state['fp_category'] == FOOD_ROOT
        assert state['fp_category_id'] == FOOD_ROOT_ID and state['fp_category_kind'] == 'food_root'
        assert state['fp_category_parent_id'] is None
        assert state['fp_menu']['root'] == {'id': FOOD_ROOT_ID, 'path': FOOD_ROOT, 'title': 'Продукты и напитки'}
        assert [leaf['id'] for leaf in state['fp_menu']['categories']] == FOOD_LEAF_IDS
        assert state['fp_next_page'] == 2 and cursor_position(state, following=True) == 10
        priced = {offer.id: offer for offer in source.catalog_price_evidence}
        assert {'1:11', '1:12', '2', '4'} <= priced.keys()
        assert priced['2'].metrics['catalog_read']['native_category_id'] == FOOD_ROOT_ID
        assert priced['4'].metrics['catalog_read']['native_category_id'] == 2528
        assert priced['4'].price_rub == 54 and not priced['4'].requires_loyalty
        assert all(offer.observed_at == first_stamp and offer.store.id == '736'
                   and offer.stock is None and offer.availability == 'unknown' for offer in priced.values())
        prices = stored_prices(initial)
        menu = await food_root_progress(initial)
        assert menu['declared_leaf_count'] == 17 and menu['completed_leaf_count'] == 0
        parent = menu['parent']
        assert parent['scope'] == 'published_food_root' and parent['total'] == 13
        assert parent['unique_products_read'] == 10 and not parent['complete'] and not parent['head_verified']
        assert not parent['compared_to_all_leaves']
        assert parent['root_only_keys'] is parent['leaf_only_keys'] is parent['overlap_keys'] is None
        assert menu['listing_evidence']['unique_listing_keys'] == 0
    finally:
        await initial.transport.close()

    api.resumed = True
    api.pages.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_saved_search(reopened, saved)
        current = reopened.catalog_queue.get(saved['id'])
        assert api.pages == [1, 2, 1] and not api.keyword_calls
        assert result['continuation']['pages_read'] == 1 and current['status'] == 'complete'
        assert len(current['seen_ids']) == 13 and cursor_position(current['state'], following=True) is None
        assert [row for row in stored_prices(reopened) if row[1] == first_stamp] == prices
        assert sorted(price for _, stamp, price in stored_prices(reopened) if stamp == resumed_stamp) == [85, 86, 87]
        root_pass, = CatalogProgress(tmp_path).rows()
        assert root_pass['scope'] == SCOPE and root_pass['published_category']['kind'] == 'food_root'
        assert root_pass['published_category']['category_id'] == FOOD_ROOT_ID
        assert root_pass['unique_products_read'] == 13 and root_pass['complete']
        assert not root_pass['full_assortment_verified']
        menu = await food_root_progress(reopened)
        parent = menu['parent']
        assert menu['declared_leaf_count'] == 17 and menu['completed_leaf_count'] == 0
        assert parent['total'] == parent['unique_products_read'] == 13
        assert parent['complete'] and parent['head_verified'] and not parent['compared_to_all_leaves']
        assert parent['root_only_keys'] is parent['leaf_only_keys'] is parent['overlap_keys'] is None
        listing = parent['listing_evidence']
        assert listing['unique_listing_keys'] == 13 and listing['keys_with_price'] == 12
        assert listing['keys_marked_age_restricted'] == 2
        assert not menu['full_assortment_verified']

        if query == 'категория produkty-i-napitki':
            # Membership reconciliation needs all verified leaves, not only a completed root.
            progress = CatalogProgress(tmp_path)
            root_category = fixprice_published_category(current['state'])
            shared = sorted(set(current['seen_ids']) - {'2', '4'})
            for leaf in current['state']['fp_menu']['categories']:
                ids = shared + ['777:77'] if leaf['id'] == 2005 else []
                progress.record('fixprice', current['state']['store'], 'direct', 'категория ' + leaf['path'], ids,
                    total=len(ids), complete=True, scope=SCOPE,
                    published_category={'category_id': leaf['id'], 'path': leaf['path'], 'title': leaf['title'],
                                        'pfm': current['state']['fp_pfm'], 'menu': root_category['menu']})
            compared = await food_root_progress(reopened)
            assert compared['declared_leaf_count'] == compared['completed_leaf_count'] == 17
            assert FOOD_ROOT_ID not in compared['completed_leaf_ids']
            assert compared['parent']['compared_to_all_leaves']
            assert compared['parent']['root_only_keys'] == 2
            assert compared['parent']['leaf_only_keys'] == 1 and compared['parent']['overlap_keys'] == 11
            assert compared['listing_evidence']['unique_listing_keys'] == 12
            assert not compared['full_assortment_verified']
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['store-context', 'count', 'boundary', 'head'])
async def test_fixprice_food_root_rejects_context_count_boundary_and_unverified_end_head(tmp_path, monkeypatch, failure):
    api = FixPriceFoodRootAPI()
    use_fixture(monkeypatch, api)
    engine = Engine(tmp_path)
    try:
        await engine.search(category_request('категория ' + FOOD_ROOT))
        saved, = engine.catalog_queue.rows()
        prices = stored_prices(engine)
    finally:
        await engine.transport.close()
    api.resumed, api.failure = True, failure
    api.pages.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_saved_search(reopened, saved)
        current = reopened.catalog_queue.get(saved['id'])
        assert current['status'] != 'complete' and not current['full_assortment_verified']
        assert stored_prices(reopened) == prices and not api.keyword_calls
        if failure == 'store-context':
            assert not api.pages and cursor_position(current['state'], following=True) == 10
            assert current['seen_ids'] == saved['seen_ids'] and current['last_error']
        else:
            assert result['status'] == 'index_restarted' and not current['seen_ids']
            assert cursor_position(current['state'], following=True) == 0
        menu = await food_root_progress(reopened)
        if menu and menu['parent']:
            assert not menu['parent']['complete'] and not menu['parent']['head_verified']
        assert menu is None or menu['completed_leaf_count'] == 0
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['root-parent', 'foreign-leaf'])
async def test_fixprice_food_root_rejects_unverified_raw_category_before_saving_prices(tmp_path, monkeypatch, failure):
    api = FixPriceFoodRootAPI()
    api.failure = failure
    use_fixture(monkeypatch, api)
    engine = Engine(tmp_path)
    try:
        response = await engine.search(category_request('категория ' + FOOD_ROOT))
        source, = engine._get_snapshot(response['search_id']).results
        assert api.pages == [1] and not api.keyword_calls
        assert source.error_code == 'category_context_unverified'
        assert not source.offers and not source.catalog_price_evidence and not stored_prices(engine)
        assert all(not row['seen_ids'] for row in engine.catalog_queue.rows())
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_fixprice_food_root_waits_for_budget_to_verify_head_before_accepting_tail(tmp_path, monkeypatch):
    api = FixPriceFoodRootAPI()
    use_fixture(monkeypatch, api)
    engine = Engine(tmp_path)
    try:
        await engine.search(category_request('категория ' + FOOD_ROOT))
        saved, = engine.catalog_queue.rows()
        prices = stored_prices(engine)
        api.resumed = True
        api.pages.clear()
        # Store card, guest session, menu, preceding page and final page consume the budget.
        stopped = await continue_saved_search(engine, saved, max_requests=5)
        assert stopped['status'] == 'request_budget' and api.pages == [1, 2]
        paused = engine.catalog_queue.get(saved['id'])
        assert paused['status'] == 'pending' and cursor_position(paused['state'], following=True) == 10
        assert paused['seen_ids'] == saved['seen_ids'] and stored_prices(engine) == prices
        menu = await food_root_progress(engine)
        assert menu['parent']['unique_products_read'] == 10 and not menu['parent']['head_verified']
        api.pages.clear()
        await continue_saved_search(engine, paused)
        assert api.pages == [1, 2, 1]
        assert engine.catalog_queue.get(saved['id'])['status'] == 'complete'
    finally:
        await engine.transport.close()
