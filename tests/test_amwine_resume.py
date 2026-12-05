import asyncio
import json
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import Budget, BudgetClient, current_budget
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import cursor_position
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key
from grocery.shopping_api import install


class AmwineAPI:
    def __init__(self):
        self.shops = {
            '9901': {'XML_ID': '9901', 'ID': '901', 'NAME': 'Москва, Тестовая улица, 4',
                     'LAT': 55.8, 'LON': 37.75, 'ACTIVE': 'Y'},
            '9902': {'XML_ID': '9902', 'ID': '902', 'NAME': 'Москва, Тестовая улица, 8',
                     'LAT': 55.8002, 'LON': 37.75, 'ACTIVE': 'Y'},
        }
        self.candidates = {'9901': [('001', 5101), ('002', 5102), ('003', 5103)], '9902': [('004', 5104)]}
        self.prices = {'002': 109, '003': 99, '004': 119}
        self.failure = None
        self.actions = []

    @staticmethod
    def context(shop):
        selected = json.dumps({'currentShop': shop})
        return f'<script id="app-address-picker-data">{selected}</script>'

    def client(self, **options):
        code = None

        def handle(request):
            nonlocal code
            path = request.url.path
            if path.endswith('/ajax_call.php'):
                data = json.dumps(list(self.shops.values()))
                return httpx.Response(200, text=f'window.Adinadin.shops = {data};\n')
            if path.endswith('/remember.php'):
                assert request.method == 'POST' and code is None
                code, = parse_qs(request.content.decode())['id']
                assert code in self.shops
                self.actions.append((code, 'select'))
                return httpx.Response(200, text='')
            assert code in self.shops
            shop = self.shops[code]
            if path == '/':
                self.actions.append((code, 'readback'))
                return httpx.Response(200, text=self.context(shop) + '{"diginetica":{"apiKey":"test"}}')
            if path == '/autocomplete':
                assert request.url.params['regionId'] == code and request.url.params['st'] == 'шоколад'
                self.actions.append((code, 'autocomplete'))
                return httpx.Response(200, json={'products': [
                    {'id': index, 'link_url': f'/catalog/shokolad-{article}/', 'attributes': {'article': [article]}}
                    for article, index in self.candidates[code]
                ]})
            assert path.startswith('/catalog/shokolad-')
            article = path.removeprefix('/catalog/shokolad-').rstrip('/')
            assert article in dict(self.candidates[code])
            self.actions.append((code, article))
            if article == '001':
                return httpx.Response(404)
            if article == '003' and self.failure == 'rate-limited':
                return httpx.Response(429)
            current, sku = shop, article
            if article == '003' and self.failure == 'foreign-store':
                current = self.shops['9902']
            if article == '003' and self.failure == 'wrong-sku':
                sku = '004'
            card = json.dumps({'@type': 'Product', 'sku': sku, 'name': f'Шоколад {article} 100 г',
                               'offers': {'price': self.prices[article], 'priceCurrency': 'RUB',
                                          'availability': 'https://schema.org/InStock'}})
            return httpx.Response(200, text=self.context(current) + f'<script type="application/ld+json">{card}</script>')

        return BudgetClient(transport=httpx.MockTransport(handle), **options)


def stored_prices(engine):
    with engine.price_history.connect() as db:
        return db.execute('SELECT identity, observed, price FROM prices ORDER BY identity, observed, price').fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'foreign-store', 'wrong-sku', 'rate-limited'],
                         ids=['verified', 'foreign-store', 'wrong-sku', 'rate-limited'])
async def test_amwine_resumes_manifest_articles_without_repricing_original_offer(tmp_path, monkeypatch, failure):
    api = AmwineAPI()
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    request = SearchRequest(
        query='шоколад', sources=['amwine'], per_source_limit=10,
        location={'source': 'test', 'address': 'Москва, Тестовая улица, 9',
                  'latitude': 55.8, 'longitude': 37.75, 'radius_m': 200},
    )
    initial = Engine(tmp_path)
    budget = Budget(6)
    token = current_budget.set(budget)
    try:
        response = await initial.search(request)
        first, = initial._get_snapshot(response['search_id']).results
        first_offer, = first.offers
        assert first.error_code == 'request_budget' and budget.used == 6
        assert first.browser_evidence['verified_branch_count'] == 1
        assert first_offer.id == '9901:5102' and first_offer.catalog_product_id == '5102'
        assert first_offer.metrics['catalog_read']['retailer_article'] == '002'
        assert first_offer.store_context_verified and first_offer.price_rub == 109
        assert first_offer.availability == 'unknown'
        original_prices = stored_prices(initial)
        assert original_prices == [(key(first_offer), first_offer.observed_at, 109)]
        assert api.actions == [('9901', step) for step in ('select', 'readback', 'autocomplete', '001', '002')]
        pending = {row['state']['store']['id']: row for row in initial.catalog_queue.rows()
                   if row['source'] == 'amwine' and row['status'] == 'pending'}
        assert set(pending) == {'9901', '9902'}
        first_cursor, second_cursor = pending['9901'], pending['9902']
        assert first_cursor['state']['product_ids'] == ['001', '002']
        assert first_cursor['seen_ids'] == ['001', '002']
        assert cursor_position(first_cursor['state'], following=True) == 2
        assert second_cursor['state']['am_candidates'] is None
        assert second_cursor['seen_ids'] == []
    finally:
        current_budget.reset(token)
        await initial.transport.close()

    api.failure = failure
    api.actions.clear()
    api.prices['002'] = 999
    reopened = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(reopened.search)
    install(app, reopened, jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            async def continue_branch(saved):
                body = {'queue_id': saved['id'], 'expected_last_attempt': saved['last_attempt'],
                        'max_pages': 1, 'max_requests': 10, 'budget_seconds': 25}
                state = (await client.post('/api/catalog-queue/continue', json=body)).raise_for_status().json()
                while state.get('status') == 'running':
                    job_id = state['job_id']
                    state = (await client.get(f'/api/catalog-queue/jobs/{job_id}')).raise_for_status().json()
                return state

            result = await asyncio.wait_for(continue_branch(first_cursor), timeout=10)
            assert api.actions == [('9901', step) for step in ('select', 'readback', '003')]
            saved = reopened.catalog_queue.get(first_cursor['id'])
            assert saved['full_assortment_verified'] is False
            assert reopened.catalog_queue.get(second_cursor['id'])['state']['am_candidates'] is None
            if failure:
                assert result['status'] != 'ok' and result['pages_read'] == 0
                assert cursor_position(saved['state'], following=True) == 2
                assert saved['seen_ids'] == ['001', '002'] and saved['last_error']
                assert stored_prices(reopened) == original_prices
            else:
                assert result['continuation']['pages_read'] == 1
                assert saved['status'] == 'complete' and saved['seen_ids'] == ['001', '002', '003']
                assert saved['state']['product_ids'] == ['003']
                source, = reopened._get_snapshot(result['search_id']).results
                resumed_offer, = source.offers
                assert resumed_offer.id == '9901:5103' and resumed_offer.catalog_product_id == '5103'
                assert resumed_offer.metrics['catalog_read']['retailer_article'] == '003'
                assert resumed_offer.store_context_verified and resumed_offer.availability == 'unknown'
                assert stored_prices(reopened) == sorted(
                    [*original_prices, (key(resumed_offer), resumed_offer.observed_at, 99)],
                )
                api.actions.clear()
                other = await asyncio.wait_for(continue_branch(second_cursor), timeout=10)
                assert other['continuation']['pages_read'] == 1
                assert api.actions == [('9902', step) for step in ('select', 'readback', 'autocomplete', '004')]
                opened = reopened.catalog_queue.get(second_cursor['id'])
                assert opened['status'] == 'complete' and opened['seen_ids'] == ['004']
                assert opened['state']['am_candidates'] is not None
                assert opened['full_assortment_verified'] is False
                assert len(stored_prices(reopened)) == 3
                assert [row for row in stored_prices(reopened) if row[0] == key(first_offer)] == original_prices

        depth = [row for row in CatalogProgress(tmp_path).rows() if row['source'] == 'amwine']
        assert any(row['store']['id'] == '9901' and row['unique_products_read'] == (2 if failure else 3)
                   for row in depth)
        assert all(row['scope'] == 'suggestions_then_branch_cards' and row['total'] is None
                   and row['full_assortment_verified'] is False for row in depth)
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await reopened.transport.close()


@pytest.mark.asyncio
async def test_amwine_keeps_discovered_candidates_when_budget_ends_before_first_card(tmp_path, monkeypatch):
    api = AmwineAPI()
    monkeypatch.setattr('grocery.amwine.BudgetClient',api.client)
    req = SearchRequest(query='шоколад',sources=['amwine'],per_source_limit=10,
        location={'source':'test','latitude':55.8,'longitude':37.75,'radius_m':200})
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    try:
        token = current_budget.set(Budget(3))
        try:
            await engine.search(req)
        finally:
            current_budget.reset(token)
        saved = engine.catalog_queue.rows()[0]
        assert saved['state']['am_candidates'] is None
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            response = await client.post('/api/catalog-queue/continue',json={
                'queue_id':saved['id'],'max_pages':1,'max_requests':4,'budget_seconds':20})
            state = response.raise_for_status().json()
            while state.get('status')=='running':
                response = await client.get(f"/api/catalog-queue/jobs/{state['job_id']}")
                state = response.raise_for_status().json()
        resumed = engine.catalog_queue.get(saved['id'])
        assert state['status']=='request_budget' and state['pages_read']==0
        assert resumed['status']=='pending' and resumed['state']['next_offset']==0
        assert resumed['remaining_rows']==3 and not resumed['seen_ids']
        assert api.actions==[('9901','select'),('9901','readback'),('9901','autocomplete')]
        assert stored_prices(engine)==[]
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()
