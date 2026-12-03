"""Published dairy category over the existing exact-store HTTP fixture."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from grocery.budget import BudgetClient
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import cursor_position
from grocery.engine import Engine
from grocery.fixprice import FixPriceNative
from grocery.models import SearchRequest
from grocery.price_history import key
from tests.test_amwine_resume import stored_prices
from tests.test_fixprice_resume import FixPriceAPI, continue_saved_search


CATEGORY = 'produkty-i-napitki/molochnye-produkty'
SCOPE = 'published_product_category'


class FixPriceCategoryAPI(FixPriceAPI):
    def __init__(self):
        super().__init__()
        self.menu_reads = 0
        self.keyword_calls = []

    @staticmethod
    def product(ident, price, **options):
        options.setdefault('name', f'Йогурт Марка {ident} 200 г')
        if ident == 3:
            options.setdefault('variant', 33)
        row = FixPriceAPI.product(ident, price, **options)
        row.update(category={'id': 2005, 'parentCategory': {'id': 2004}},
                   url=f'{CATEGORY}/p-{ident}-test')
        if ident == 2:
            # The leaf endpoint also publishes nominal food-root records.
            row.update(category={'id': 2004, 'parentCategory': None}, url='produkty-i-napitki/p-2-test')
        if ident == 4:
            row.update(category={'id': 2528, 'parentCategory': None}, url='spets-tsena-po-karte/p-4-test',
                       specialPrice={'price': '50'})
        row['inStock'] = 0 if ident == 3 else None if ident == 12 else 100
        return row

    def client(self):
        # Reuse the existing mocked store/auth/card protocol; this client never sends requests.
        bootstrap = super().client()._transport.handler

        def handle(request):
            path = request.url.path.removeprefix('/buyer/v1')
            if path == '/product/search':
                self.keyword_calls.append(path)
                raise AssertionError('A category must never fall back to keyword search')
            if path not in ('/category/menu', '/product/in/' + CATEGORY):
                return bootstrap(request)
            assert request.headers['x-pfm'] == self.store['pfm']
            assert request.headers['x-delivery-type'] == 'store:' + self.store['pfm']
            assert request.headers['X-Key'] == 'fixture-disposable'
            if path == '/category/menu':
                assert request.method == 'GET'
                self.menu_reads += 1
                return httpx.Response(200, json=[{
                    'id': 2004, 'alias': 'produkty-i-napitki', 'title': 'Продукты и напитки', 'items': [{
                        'id': 2006 if self.failure == 'menu-category' else 2005,
                        'alias': 'molochnye-produkty', 'title': 'Молочные продукты', 'url': CATEGORY,
                    }],
                }])
            assert request.method == 'POST'
            assert request.url.params['sort'] == 'min' and request.url.params['limit'] == '10'
            body = json.loads(request.content)
            assert body['category'] == CATEGORY and 'searchText' not in body
            page = int(request.url.params['page'])
            self.pages.append(page)
            assert page in (1, 2)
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


def category_request():
    return SearchRequest(query='категория молочных продуктов', sources=['fixprice'], per_source_limit=10,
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
