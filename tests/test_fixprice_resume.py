import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import BudgetClient
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import cursor_position
from grocery.engine import Engine
from grocery.fixprice import FixPriceNative
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key
from grocery.shopping_api import install
from tests.test_amwine_resume import stored_prices


class FixPriceAPI:
    store = {'id': 736, 'pfm': 'A2658', 'address': 'Москва, Тестовая улица, 9', 'cityId': 3,
             'latitude': 55.8, 'longitude': 37.75, 'isActive': True, 'temporarilyClosed': False}

    def __init__(self):
        self.pages = []
        self.failure = None
        self.resumed = False

    @staticmethod
    def product(ident, price, *, variant=None, name=None, food=True):
        category = 'produkty-i-napitki' if food else 'bytovaya-himiya'
        row = {'id': ident, 'title': name or f'Вода питьевая Марка {ident} 0,5 л', 'price': str(price),
               'url': f'{category}/p-{ident}-test', 'active': True, 'forbidden': False, 'inStock': 100}
        if variant is not None:
            row.update(variantId=variant, variantCount=3)
        return row

    def client(self):
        def handle(request):
            assert request.url.host == 'api.fix-price.com'
            path = request.url.path.removeprefix('/buyer/v1')
            if path == '/location/city/3':
                return httpx.Response(200, json={'id': 3, 'title': 'Москва', 'latitude': 55.755819,
                                                'longitude': 37.617644})
            if path == '/store':
                assert request.url.params['cityId'] == '3'
                return httpx.Response(200, json=[self.store])
            if path == '/store/736':
                return httpx.Response(200, json=self.store)
            if path == '/auth/check':
                return httpx.Response(200, json={}, headers={'X-Key': 'fixture-disposable'})
            assert request.headers['x-pfm'] == self.store['pfm']
            assert request.headers['x-delivery-type'] == 'store:' + self.store['pfm']
            assert request.headers['X-Key'] == 'fixture-disposable'
            if path != '/product/search':
                assert path.startswith('/product/')
                ident = int(path.rsplit('/', 1)[-1])
                if ident == 10 and self.failure == 'label-rate-limit':
                    return httpx.Response(429)
                detail = {'id': ident, 'title': self.product(ident, 1)['title']}
                if ident == 1:
                    detail.update(extraDescriptions=[{'alias': 'nutritionalValue',
                                                       'value': 'На 100 г: белки 5 г, жиры 4 г, углеводы 3 г. 80 ккал.'}],
                                  variants=[{'id': 99, 'price': '25', 'count': 5,
                                             'properties': [{'alias': 'variant', 'value': 'Особый вкус 99'}]},
                                            {'id': 12, 'extraDescriptions': [{'alias': 'nutritionalValue',
                                                'value': 'На 100 г: белки 7 г, жиры 4 г, углеводы 3 г. 88 ккал.'}]}])
                return httpx.Response(200, json=detail)
            assert request.method == 'POST'
            page = int(request.url.params['page'])
            assert request.url.params['limit'] == '10' and request.url.params['autocomplete'] == '0'
            assert request.url.params['sort'] == 'min' and json.loads(request.content)['searchText'] == 'вода'
            self.pages.append(page)
            if page == 1:
                # The boundary can be revalidated without refreshing prices from this page.
                data = [self.product(1, 299 if self.resumed else 29, variant=11),
                        self.product(1, 399 if self.resumed else 39, variant=12),
                        self.product(2, 45), self.product(3, 0), self.product(4, 55, name='Шоколад 100 г'),
                        *[self.product(i, 60 + i) for i in range(5, 9)], self.product(9, 69, food=False)]
                if self.failure == 'order':
                    data[0], data[1] = data[1], data[0]
            else:
                assert page == 2
                if self.failure == 'rate-limit':
                    return httpx.Response(429)
                data = [self.product(10, 85), self.product(11, 86, name='Пряники 200 г')]
            count = '13' if self.failure == 'total' and page == 2 else '12'
            return httpx.Response(200, headers={'x-count': count}, json={'zeroQueries': False, 'products': data})

        return BudgetClient(transport=httpx.MockTransport(handle))


async def continue_saved_search(engine, saved, *, max_requests=16):
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            async def submit():
                body = {'queue_id': saved['id'], 'expected_last_attempt': saved['last_attempt'],
                        'max_pages': 2, 'max_requests': max_requests, 'budget_seconds': 25}
                state = (await client.post('/api/catalog-queue/continue', json=body)).raise_for_status().json()
                while state.get('status') == 'running':
                    job_id = state['job_id']
                    state = (await client.get(f'/api/catalog-queue/jobs/{job_id}')).raise_for_status().json()
                return state

            return await asyncio.wait_for(submit(), timeout=10)
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'order', 'total', 'rate-limit', 'label-rate-limit'],
                         ids=['verified', 'same-count-different-order', 'different-total', 'rate-limited', 'label-rate-limited'])
async def test_fixprice_resumes_verified_keyword_pages(tmp_path, monkeypatch, failure):
    api = FixPriceAPI()
    initialize = FixPriceNative.__init__

    def use_fixture(self, client_factory=None):
        initialize(self, client_factory or api.client)

    monkeypatch.setattr(FixPriceNative, '__init__', use_fixture)
    observed = datetime.now(timezone.utc)
    first_stamp = (observed - timedelta(seconds=30)).isoformat()
    resumed_stamp = observed.isoformat()
    monkeypatch.setattr('grocery.fixprice.now', lambda: resumed_stamp if api.resumed else first_stamp)
    request = SearchRequest(
        query='вода', sources=['fixprice'], per_source_limit=10,
        location={'source': 'test', 'address': 'Москва, Тестовая улица, 1',
                  'latitude': 55.8, 'longitude': 37.75, 'radius_m': 200},
    )
    initial = Engine(tmp_path)
    try:
        response = await initial.search(request)
        first, = initial._get_snapshot(response['search_id']).results
        assert api.pages == [1]
        priced = {offer.id: offer for offer in first.catalog_price_evidence}
        assert set(priced) == {'1:11', '1:12', '2', '4', '5', '6', '7', '8'}
        assert {o.id for o in first.offers} == set(priced) - {'4'}
        first_variant, second_variant = priced['1:11'], priced['1:12']
        assert first_variant.catalog_product_id == second_variant.catalog_product_id == '1'
        assert key(first_variant) != key(second_variant)
        assert first_variant.price_rub == 29 and second_variant.price_rub == 39
        assert first_variant.nutrition.basis == 'unknown'
        assert 'Особый вкус 99' not in first_variant.model_dump_json()
        assert second_variant.nutrition.basis == '100g' and second_variant.nutrition.protein == 7
        assert second_variant.metrics['catalog_read']['nutrition_scope'] == 'variant'
        assert second_variant.metrics['catalog_read']['nutrition_observed_at'] == first_stamp
        assert all(o.store.id == '736' and o.store_context_verified and o.stock is None
                   and o.availability == 'unknown' for o in first.catalog_price_evidence)
        first_prices = sorted((key(o), first_stamp, o.price_rub) for o in priced.values())
        assert stored_prices(initial) == first_prices
        saved, = initial.catalog_queue.rows()
        first_ids = ['1:11', '1:12', *map(str, range(2, 10))]
        assert saved['status'] == 'pending' and saved['state']['fp_pfm'] == 'A2658'
        assert saved['state']['fp_page_size'] == 10 and saved['state']['fp_next_page'] == 2
        assert saved['state']['product_ids'] == first_ids
        assert set(saved['seen_ids']) == set(first_ids)
        assert cursor_position(saved['state'], following=True) == 10
    finally:
        await initial.transport.close()

    api.failure = failure
    api.resumed = True
    api.pages.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_saved_search(reopened, saved)
        updated = reopened.catalog_queue.get(saved['id'])
        assert updated['full_assortment_verified'] is False
        prices = stored_prices(reopened)
        assert [price for price in prices if price[1] == first_stamp] == first_prices
        if failure in (None, 'label-rate-limit'):
            assert api.pages == [1, 2]
            assert result['continuation']['pages_read'] == 1
            assert updated['status'] == 'complete' and updated['state']['total_index_hits'] == 12
            if failure == 'label-rate-limit':
                assert result['continuation']['stop_reason'] == 'rate_limited'
                assert result['continuation']['failure_scope'] == 'source'
            assert set(updated['seen_ids']) == {*first_ids, '10', '11'}
            assert cursor_position(updated['state'], following=True) is None
            assert sorted(price for _, stamp, price in prices if stamp == resumed_stamp) == [85, 86]
            depth, = [row for row in CatalogProgress(tmp_path).rows() if row['source'] == 'fixprice']
            assert depth['store']['id'] == '736' and depth['scope'] == 'search_results'
            assert depth['complete'] and depth['unique_products_read'] == 12 and depth['pages'] == 2
            assert depth['sku_price_observations']['with_saved_price_evidence'] == 10
            assert depth['sku_price_observations']['outside_food_scope'] == 1
            assert depth['unresolved_price_reasons'] == {'numeric_price_missing': 1, 'outside_food_scope': 1}
            assert depth['sku_nutrition_observations'] == {
                'with_label_values': 1, 'with_complete_macros': 1, 'priced_skus': 10,
            }
            assert depth['full_assortment_verified'] is False
        elif failure == 'rate-limit':
            assert api.pages == [1, 2]
            assert result['status'] == 'rate_limited' and result['pages_read'] == 0
            assert cursor_position(updated['state'], following=True) == 10
            assert updated['last_error'] == 'rate_limited'
            assert updated['seen_ids'] == saved['seen_ids'] and prices == first_prices
        else:
            assert api.pages == ([1] if failure == 'order' else [1, 2])
            assert result['status'] == 'index_restarted' and result['pages_read'] == 0
            assert cursor_position(updated['state'], following=True) == 0
            assert not updated['seen_ids'] and prices == first_prices
    finally:
        await reopened.transport.close()
