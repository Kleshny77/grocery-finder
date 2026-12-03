import asyncio
import json
import sqlite3
from contextlib import closing
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import Budget, BudgetClient, current_budget
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key
from grocery.shopping_api import install
from tests.test_amwine_resume import stored_prices


CATEGORY = '/catalog/product/konditerskie_izdeliya/shokolad/'
PRICES = {'001': 99, '002': 109, '003': 119, '004': 139}
LISTING_SCOPE = 'published_product_category'
PRICE_SCOPE = 'category_then_branch_cards'


class AmwineCategoryAPI:
    shop = {'XML_ID': '9901', 'ID': '901', 'NAME': 'Москва, Тестовая улица, 4', 'ACTIVE': 'Y',
            'LAT': 55.8, 'LON': 37.75}

    def __init__(self):
        self.first_page = ['001', '002']
        self.listings = []
        self.cards = []

    def client(self, **options):
        selected = False
        readback = False
        picker_data = json.dumps({'currentShop': self.shop})
        context = f'<script id="app-address-picker-data">{picker_data}</script>'

        def handle(request):
            nonlocal selected, readback
            path = request.url.path
            assert request.url.host == 'amwine.ru'
            if path.endswith('/ajax_call.php'):
                data = json.dumps([self.shop])
                return httpx.Response(200, text=f'window.Adinadin.shops = {data};\n')
            if path.endswith('/remember.php'):
                assert request.method == 'POST' and not selected
                assert parse_qs(request.content.decode()) == {'id': [self.shop['XML_ID']]}
                selected = True
                return httpx.Response(200)
            assert selected
            if path == '/':
                readback = True
                return httpx.Response(200, text=context)
            assert readback
            if path == CATEGORY:
                page = int(request.url.params.get('page', 1))
                assert page in (1, 2)
                self.listings.append(page)
                ids = self.first_page if page == 1 else ['003']
                articles = ''.join(
                    f'<article data-id="{5100 + int(article)}" data-article="{article}">'
                    f'<a href="/catalog/shokolad-{article}/">Шоколад {article}</a></article>'
                    for article in ids
                )
                data = json.dumps({'listing': {'productsTotalCount': 3}})
                return httpx.Response(200, text=context + '<h1>Шоколад</h1>' + articles
                                      + f'<script id="catalog-listing-initial-data" type="application/json">{data}</script>')
            assert path.startswith('/catalog/shokolad-')
            article = path.removeprefix('/catalog/shokolad-').rstrip('/')
            self.cards.append(article)
            card = json.dumps({'@type': 'Product', 'sku': article, 'name': f'Шоколад {article} 100 г',
                               'offers': {'price': PRICES[article], 'priceCurrency': 'RUB',
                                          'availability': 'https://schema.org/InStock'}})
            return httpx.Response(200, text=context + f'<script type="application/ld+json">{card}</script>')

        return BudgetClient(transport=httpx.MockTransport(handle), **options)


def saved_membership(runtime):
    # CatalogProgress.rows exposes counts. Inspect the stored member IDs to catch a mixed pass with the same count.
    path = CatalogProgress(runtime).path
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        rows = [json.loads(data) for data, in db.execute('SELECT data FROM passes')]
    listing = [row for row in rows if row['source'] == 'amwine' and row['scope'] == LISTING_SCOPE]
    return set(listing[0]['ids']) if listing else set()


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['unchanged', 'reordered', 'replaced'])
async def test_amwine_category_resumes_membership_before_reading_address_prices(tmp_path, monkeypatch, boundary):
    api = AmwineCategoryAPI()
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    request = SearchRequest(
        query='категория шоколада', sources=['amwine'], per_source_limit=10,
        location={'source': 'test', 'address': 'Москва, Тестовая улица, 9',
                  'latitude': 55.8, 'longitude': 37.75, 'radius_m': 200},
    )
    initial = Engine(tmp_path)
    budget = Budget(4)
    token = current_budget.set(budget)
    try:
        response = await initial.search(request)
        first, = initial._get_snapshot(response['search_id']).results
        assert first.error_code == 'request_budget' and budget.used == 4
        assert first.offers == [] and stored_prices(initial) == []
        assert api.listings == [1] and api.cards == []
        rows = CatalogProgress(tmp_path).rows()
        listing, = [row for row in rows if row['scope'] == LISTING_SCOPE]
        assert listing['unique_products_read'] == 2 and listing['total'] == 3
        assert listing['complete'] is False and listing['full_assortment_verified'] is False
        assert saved_membership(tmp_path) == {'001', '002'}
        saved, = [row for row in initial.catalog_queue.rows()
                  if row['source'] == 'amwine' and row['status'] == 'pending']
    finally:
        current_budget.reset(token)
        await initial.transport.close()

    api.listings.clear()
    if boundary == 'reordered':
        api.first_page.reverse()
    elif boundary == 'replaced':
        api.first_page[-1] = '004'
    reopened = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(reopened.search)
    install(app, reopened, jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            async def submit():
                body = {'queue_id': saved['id'], 'expected_last_attempt': saved['last_attempt'],
                        'max_pages': 2, 'max_requests': 12, 'budget_seconds': 25}
                state = (await client.post('/api/catalog-queue/continue', json=body)).raise_for_status().json()
                while state.get('status') == 'running':
                    job_id = state['job_id']
                    state = (await client.get(f'/api/catalog-queue/jobs/{job_id}')).raise_for_status().json()
                return state

            result = await asyncio.wait_for(submit(), timeout=10)

        depths = {row['scope']: row for row in CatalogProgress(tmp_path).rows() if row['source'] == 'amwine'}
        assert all(row['full_assortment_verified'] is False for row in depths.values())
        if boundary != 'unchanged':
            assert api.listings == [1] and api.cards == []
            assert result['status'] == 'index_restarted' and result['pages_read'] == 0
            assert saved_membership(tmp_path) in (set(), {'001', '002'})
            assert not depths.get(LISTING_SCOPE, {}).get('complete')
            assert stored_prices(reopened) == []
        else:
            assert api.listings == [1, 2] and api.cards == ['001', '002', '003']
            assert set(depths) == {LISTING_SCOPE, PRICE_SCOPE}
            membership = depths[LISTING_SCOPE]
            assert membership['unique_products_read'] == membership['total'] == 3
            assert membership['complete'] and membership['pages'] == 2
            assert saved_membership(tmp_path) == {'001', '002', '003'}
            prices = depths[PRICE_SCOPE]
            assert prices['unique_products_read'] == 3
            assert prices['sku_price_observations']['with_saved_price_evidence'] == 3
            source, = reopened._get_snapshot(result['search_id']).results
            offers = {offer.metrics['catalog_read']['retailer_article']: offer for offer in source.offers}
            assert set(offers) == {'001', '002', '003'}
            for article, offer in offers.items():
                assert offer.id == f'9901:{5100 + int(article)}'
                assert offer.store.id == '9901' and offer.store_context_verified
                assert offer.price_rub == PRICES[article] and offer.availability == 'unknown'
            assert stored_prices(reopened) == sorted(
                (key(offer), offer.observed_at, offer.price_rub) for offer in offers.values()
            )
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await reopened.transport.close()
