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
from grocery.catalog_queue import cursor_position
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key
from grocery.shopping_api import install
from tests.test_amwine_resume import stored_prices
from tests.test_magnolia_category import category_api


CATEGORY = '/catalog/product/konditerskie_izdeliya/shokolad/'
SNACKS = '/catalog/product/sneki/'
PRODUCTS = '/catalog/product/'
SOFT_DRINKS = '/catalog/voda_i_soki/'
CATEGORY_FIXTURES = {
    CATEGORY: ('Шоколад', 'shokolad', 'Шоколад'),
    SNACKS: ('Снеки', 'suhariki', 'Сухарики'),
    PRODUCTS: ('Продукты', 'sok', 'Сок'),
    SOFT_DRINKS: ('Безалкогольные напитки', 'sok', 'Сок'),
}
PRICES = {'001': 99, '002': 109, '003': 119, '004': 139}
LISTING_SCOPE = 'published_product_category'
PRICE_SCOPE = 'category_then_branch_cards'


class AmwineCategoryAPI:
    shop = {'XML_ID': '9901', 'ID': '901', 'NAME': 'Москва, Тестовая улица, 4', 'ACTIVE': 'Y',
            'LAT': 55.8, 'LON': 37.75}

    def __init__(self, category=CATEGORY):
        self.category = category
        _, self.product_slug, self.product_title = CATEGORY_FIXTURES[category]
        self.first_page = ['001', '002']
        self.last_page = ['003']
        self.listing_slots = {}
        self.card_skus = {}
        self.listings = []
        self.cards = []
        self.card_prices = dict(PRICES)
        self.card_availability = {sku: 'https://schema.org/InStock' for sku in PRICES}
        self.card_detail_markup = {}
        self.card_failure = None
        self.listing_failure = None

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
            if path in (self.category, CATEGORY):
                page = int(request.url.params.get('page', 1))
                assert page in (1, 2)
                if self.category == SNACKS and path == SNACKS and self.listing_failure == 'redirect':
                    return httpx.Response(302, headers={'Location': CATEGORY})
                head_changed = self.listing_failure == 'head_changed' and page == 1 and 2 in self.listings
                self.listings.append(page)
                if page == 2 and self.listing_failure == 'forbidden':
                    return httpx.Response(403)
                ids = self.first_page if page == 1 else self.last_page
                if head_changed:
                    ids = ['001', '004']
                articles = ''.join(self.listing_slot(article) for article in ids)
                data = json.dumps({'listing': {'productsTotalCount': len(self.first_page)+len(self.last_page)}})
                heading = CATEGORY_FIXTURES[path][0] if self.listing_failure != 'heading' else 'Шоколад'
                if path != CATEGORY and page > 1:
                    suffix = page + 1 if self.listing_failure == 'heading_page' else page
                    heading += f'. Страница {suffix}'
                listing_context = context
                if self.listing_failure in ('xml_id', 'internal_id'):
                    key = 'XML_ID' if self.listing_failure == 'xml_id' else 'ID'
                    other = json.dumps({'currentShop': {**self.shop, key: '902'}})
                    listing_context = f'<script id="app-address-picker-data">{other}</script>'
                return httpx.Response(200, text=listing_context + f'<h1>{heading}</h1>' + articles
                                      + f'<script id="catalog-listing-initial-data" type="application/json">{data}</script>')
            assert path.startswith(f'/catalog/{self.product_slug}-')
            article = path.removeprefix(f'/catalog/{self.product_slug}-').rstrip('/')
            self.cards.append(article)
            terms = {'price': self.card_prices[article], 'priceCurrency': 'RUB'}
            if article in self.card_availability:
                terms['availability'] = self.card_availability[article]
            if article == '003' and self.card_failure == 'store':
                other = json.dumps({'currentShop': {**self.shop, 'ID': '902'}})
                card_context = f'<script id="app-address-picker-data">{other}</script>'
            else:
                card_context = context
            sku = '004' if article == '003' and self.card_failure == 'sku' else article
            product = {'@type': 'Product', 'name': f'{self.product_title} {article} 100 г', 'offers': terms}
            if (sku := self.card_skus.get(article,sku)) is not None:
                product['sku'] = sku
            card = json.dumps(product)
            return httpx.Response(200, text=card_context + f'<script type="application/ld+json">{card}</script>'
                                  + self.card_detail_markup.get(article,''))

        return BudgetClient(transport=httpx.MockTransport(handle), **options)

    def listing_slot(self, article):
        native_id, listed_article, hrefs = self.listing_slots.get(article,(
            str(5100 + int(article)),article,[f'/catalog/{self.product_slug}-{article}/']))
        links = ''.join(f'<a href="{href}">{self.product_title} {article}</a>' for href in hrefs)
        return f'<article data-id="{native_id}" data-article="{listed_article}">{links}</article>'


def saved_passes(runtime):
    # CatalogProgress.rows exposes counts. Inspect the stored identities as well.
    path = CatalogProgress(runtime).path
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        rows = (json.loads(data) for data, in db.execute('SELECT data FROM passes'))
        return {row['scope']: row for row in rows if row['source'] == 'amwine'}


def saved_membership(runtime):
    return set(saved_passes(runtime).get(LISTING_SCOPE, {}).get('ids', []))


def category_request(query='категория шоколада'):
    return SearchRequest(
        query=query, sources=['amwine'], per_source_limit=10,
        location={'source': 'test', 'address': 'Москва, Тестовая улица, 9',
                  'latitude': 55.8, 'longitude': 37.75, 'radius_m': 200},
    )


async def continue_category(engine, saved, *, max_requests=12):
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
@pytest.mark.parametrize('boundary', ['unchanged', 'reordered', 'replaced'])
async def test_amwine_category_resumes_membership_before_reading_address_prices(tmp_path, monkeypatch, boundary):
    api = AmwineCategoryAPI()
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    initial = Engine(tmp_path)
    budget = Budget(4)
    token = current_budget.set(budget)
    try:
        response = await initial.search(category_request())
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
    try:
        result = await continue_category(reopened, saved)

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
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('listing_failure', 'error'), [
    (None, None),
    ('heading', 'category_context_unverified'),
    ('heading_page', 'category_context_unverified'),
    ('redirect', 'category_context_unverified'),
    ('xml_id', 'store_context_unverified'),
    ('internal_id', 'store_context_unverified'),
    ('head_changed', 'page_changed'),
    ('head_budget', None),
])
async def test_amwine_snacks_resume_requires_exact_category_and_branch(tmp_path, monkeypatch, listing_failure, error):
    api = AmwineCategoryAPI(SNACKS)
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    initial = Engine(tmp_path)
    token = current_budget.set(Budget(4))
    try:
        await initial.search(category_request('Категория снеки'))
        saved, = initial.catalog_queue.rows()
        assert saved['state']['am_category'] == SNACKS and saved['state']['am_listing_next_page'] == 2
        assert saved_membership(tmp_path) == {'001', '002'}
        assert api.listings == [1] and api.cards == []
    finally:
        current_budget.reset(token)
        await initial.transport.close()

    api.listing_failure = listing_failure
    api.listings.clear()
    reopened = Engine(tmp_path)
    try:
        if listing_failure == 'head_budget':
            await continue_category(reopened, saved, max_requests=5)
            assert api.listings == [1, 2] and api.cards == []
            assert saved_membership(tmp_path) == {'001', '002'}
            saved = reopened.catalog_queue.get(saved['id'])
            assert saved['state']['am_listing_next_page'] == 2
            api.listings.clear()

        result = await continue_category(reopened, saved)
        depths = saved_passes(tmp_path)
        if error is None:
            assert api.listings == [1, 2, 1] and api.cards == ['001', '002', '003']
            assert depths[LISTING_SCOPE]['end_reached'] is True and depths[LISTING_SCOPE]['total'] == 3
            assert depths[LISTING_SCOPE]['sku_categories'] == {sku: [SNACKS] for sku in api.cards}
            assert len(depths[PRICE_SCOPE]['sku_prices']) == 3
        else:
            assert api.cards == [] and not depths.get(PRICE_SCOPE, {}).get('ids')
            assert '003' not in saved_membership(tmp_path)
            if listing_failure == 'head_changed':
                assert api.listings == [1, 2, 1] and result['status'] == 'index_restarted'
            else:
                cursor = reopened.catalog_queue.get(saved['id'])
                assert saved_membership(tmp_path) == {'001', '002'}
                assert cursor['last_error'] == error and cursor['state']['am_listing_next_page'] == 2
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('card_failure', 'legacy_unnamed_card'), [
    (None, False), ('sku', False), ('store', False), (None, True),
], ids=['verified', 'wrong-sku', 'wrong-store', 'legacy-unnamed-card'])
async def test_amwine_queue_persists_card_fields_separately_from_prices(
        tmp_path, monkeypatch, card_failure, legacy_unnamed_card):
    api = AmwineCategoryAPI()
    api.card_prices['002'] = 0
    api.card_availability['002'] = 'https://schema.org/OutOfStock'
    del api.card_availability['003']
    if card_failure:
        api.card_failure = card_failure
        api.card_availability['003'] = 'https://schema.org/OutOfStock'
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    initial = Engine(tmp_path)
    token = current_budget.set(Budget(6))
    try:
        response = await initial.search(category_request())
        first, = initial._get_snapshot(response['search_id']).results
        offer, = first.offers
        assert first.error_code == 'request_budget'
        assert offer.price_rub == 99 and offer.availability == 'unknown'
        assert offer.stock is None and offer.nutrition.basis == 'unknown'
        first_card, = first.browser_evidence['card_observations']
        assert first_card['retailer_article'] == '001'
        assert first_card['published_availability'] == 'in_stock'
        assert api.listings == [1, 2] and api.cards == ['001']
        saved, = [row for row in initial.catalog_queue.rows() if row['source'] == 'amwine']
        assert cursor_position(saved['state'], following=True) == 1
        original_prices = [(key(offer), offer.observed_at, 99)]
        assert stored_prices(initial) == original_prices
    finally:
        current_budget.reset(token)
        await initial.transport.close()

    reopened = Engine(tmp_path)
    try:
        result = await continue_category(reopened, saved)
        assert api.listings == [1, 2] and api.cards == ['001', '002', '003']
        source, = reopened._get_snapshot(result['search_id']).results
        updated = reopened.catalog_queue.get(saved['id'])
        passes = saved_passes(tmp_path)
        assert not passes[LISTING_SCOPE].get('sku_card_observations')
        prices = passes[PRICE_SCOPE]
        observations = prices['sku_card_observations']
        expected = {'001': 'in_stock', '002': 'out_of_stock'}
        if card_failure:
            assert source.offers == []
            assert stored_prices(reopened) == original_prices
            assert cursor_position(updated['state'], following=True) == 2
            assert updated['last_error'] == ('product_context_unverified' if card_failure == 'sku'
                                             else 'store_context_unverified')
        else:
            expected['003'] = 'unknown'
            last_offer, = source.offers
            assert last_offer.metrics['catalog_read']['retailer_article'] == '003'
            assert last_offer.price_rub == 119 and last_offer.availability == 'unknown'
            assert last_offer.stock is None and last_offer.nutrition.basis == 'unknown'
            assert stored_prices(reopened) == sorted(
                [*original_prices, (key(last_offer), last_offer.observed_at, 119)],
            )
            assert updated['status'] == 'complete'
        assert set(prices['sku_prices']) == set(expected) - {'002'}
        assert set(observations) == set(expected)
        assert observations['001']['observed_at'] == first_card['observed_at']
        for article, availability in expected.items():
            observation = observations[article]
            assert observation['retailer_article'] == article
            assert str(observation['native_product_id']) == str(5100 + int(article))
            assert observation['store_id'] == '9901' and observation['am_internal_id'] == '901'
            assert observation['url'] == f'https://amwine.ru/catalog/shokolad-{article}/'
            assert observation['published_availability'] == availability
            assert observation['nutrition_basis'] == 'unknown' and observation['nutrition_status'] == 'unconfirmed'
            assert observation['physical_stock_verified'] is False
            assert observation['name'] == f'Шоколад {article} 100 г'

        if legacy_unnamed_card:
            del observations['001']['name']
            del observations['002']['name']
            with closing(sqlite3.connect(CatalogProgress(tmp_path).path)) as db, db:
                db.execute('UPDATE passes SET data = ? WHERE key = ?', (json.dumps(prices), prices['key']))

        async with category_api(reopened) as client:
            payload = (await client.get('/api/catalog-progress')).raise_for_status().json()
        depth, = [row for row in payload['passes']
                  if row['source'] == 'amwine' and row['scope'] == PRICE_SCOPE]
        assert depth['full_assortment_verified'] is False
        coverage = depth['catalog_field_coverage']
        assert coverage['exact_name'] == {'confirmed': len(expected) - int(legacy_unnamed_card),
                                          'total': len(expected)}
        assert coverage['availability'] == {'confirmed': 2, 'total': len(expected)}
        assert coverage['complete_card'] == {'confirmed': 0, 'total': len(expected)}
        assert depth['card_observations'] == {
            'checked_for_availability': len(expected), 'seller_in_stock': 1,
            'seller_out_of_stock': 1, 'seller_limited': 0, 'seller_unknown': int(card_failure is None),
            'nutrition_not_read': 0, 'nutrition_partial': 0, 'nutrition_unconfirmed': len(expected),
            'physical_stock_verified': False,
        }
    finally:
        await reopened.transport.close()


async def start_amwine_category(engine, query, path):
    token = current_budget.set(Budget(4))
    try:
        response = await engine.search(category_request(query))
        source, = engine._get_snapshot(response['search_id']).results
        assert source.error_code == 'request_budget'
        assert source.offers == []
    finally:
        current_budget.reset(token)
    row, = [item for item in engine.catalog_queue.rows() if item['state'].get('am_category') == path]
    assert row['state']['am_listing_next_page'] == 2
    return row


@pytest.mark.asyncio
async def test_amwine_published_food_and_drink_roots_keep_separate_overlapping_evidence(tmp_path, monkeypatch):
    categories = {PRODUCTS: 'категория продукты', SOFT_DRINKS: 'категория безалкогольные напитки'}
    engine = Engine(tmp_path)
    try:
        for path, query in categories.items():
            api = AmwineCategoryAPI(path)
            monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
            row = await start_amwine_category(engine, query, path)
            assert api.listings == [1] and api.cards == []
            api.listings.clear()

            result = await continue_category(engine, row)
            assert api.listings == [1, 2, 1] and api.cards == ['001', '002', '003']
            assert engine.catalog_queue.get(row['id'])['status'] == 'complete'
            source, = engine._get_snapshot(result['search_id']).results
            assert {offer.metrics['catalog_read']['category_path'] for offer in source.offers} == {path}
            assert {offer.store.id for offer in source.offers} == {'9901'}

        progress = CatalogProgress(tmp_path)
        articles = {}
        for path, query in categories.items():
            listing = progress.saved_pass('amwine', '9901', 'direct', query, json.dumps(['901',path,LISTING_SCOPE]))
            assert listing['end_reached'] and listing['total'] == 3
            assert listing['sku_categories'] == {sku:[path] for sku in ('001','002','003')}
            articles[path] = set(listing['ids'])
        assert articles[PRODUCTS] == articles[SOFT_DRINKS] == {'001','002','003'}

        async with category_api(engine) as client:
            report = (await client.get('/api/catalog-progress')).raise_for_status().json()
        amwine_passes = [item for item in report['passes'] if item['source'] == 'amwine']
        assert sorted((item['query'],item['scope']) for item in amwine_passes) == sorted(
            (query,scope) for query in categories.values() for scope in (LISTING_SCOPE,PRICE_SCOPE))
        assert all(not item['full_assortment_verified'] for item in amwine_passes)
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('failure', 'error'), [
    ('heading_page', 'category_context_unverified'),
    ('forbidden', 'http_forbidden'),
])
async def test_amwine_drinks_preserves_listing_cursor_on_context_or_access_failure(tmp_path, monkeypatch, failure, error):
    api = AmwineCategoryAPI(SOFT_DRINKS)
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    engine = Engine(tmp_path)
    try:
        row = await start_amwine_category(engine, 'категория безалкогольные напитки', SOFT_DRINKS)
        api.listings.clear()
        api.listing_failure = failure
        await continue_category(engine, row)
        failed = engine.catalog_queue.get(row['id'])
        assert failed['last_error'] == error and failed['state']['am_listing_next_page'] == 2
        assert api.listings == [1, 2] and api.cards == []
        assert saved_membership(tmp_path) == {'001','002'} and stored_prices(engine) == []
        repeated = await continue_category(engine, failed)
        assert repeated['status'] == 'backoff'
        assert api.listings == [1, 2] and api.cards == []
    finally:
        await engine.transport.close()


async def amwine_scope_report(engine):
    async with category_api(engine) as client:
        report = (await client.get('/api/catalog-progress')).raise_for_status().json()
    return {item['scope']:item for item in report['passes']
            if item['source'] == 'amwine' and item['store']['id'] == '9901'}


@pytest.mark.asyncio
@pytest.mark.parametrize(('published_sku','article'), [('003','003'), (990003,'990003')])
async def test_amwine_blank_articles_resume_listing_and_need_exact_card_evidence(
        tmp_path, monkeypatch, published_sku, article):
    api = AmwineCategoryAPI(SOFT_DRINKS)
    api.last_page = ['003','004']
    api.listing_slots['003'] = ('5103','',['/catalog/sok-003/','/catalog/sok-003/'])
    api.listing_slots['004'] = ('5104','  ',['/catalog/sok-004/'])
    # The fourth card publishes a price and InStock without identifying the article.
    api.card_skus.update({'003':published_sku,'004':None})
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    query = 'категория безалкогольные напитки'
    initial = Engine(tmp_path)
    try:
        old = await start_amwine_category(initial, query, SOFT_DRINKS)
        assert old['state']['am_listing_rows'] == [
            {'id':'5101','article':'001','path':'/catalog/sok-001/'},
            {'id':'5102','article':'002','path':'/catalog/sok-002/'},
        ]
        listing = saved_passes(tmp_path)[LISTING_SCOPE]
        assert set(listing['ids']) == {'001','002'}
        # Before slot diagnostics existed, accepted listing passes stored only SKU progress.
        listing.pop('amwine_listing_slots',None)
        with closing(sqlite3.connect(CatalogProgress(tmp_path).path)) as db,db:
            db.execute('UPDATE passes SET data = ? WHERE key = ?', (json.dumps(listing),listing['key']))
    finally:
        await initial.transport.close()

    reopened = Engine(tmp_path)
    try:
        api.listings.clear()
        await continue_category(reopened, old, max_requests=6)
        staged = reopened.catalog_queue.get(old['id'])
        assert api.listings == [1,2,1] and api.cards == []
        assert staged['state']['am_listing_rows'] == old['state']['am_listing_rows'] + [
            {'id':'5103','article':None,'path':'/catalog/sok-003/'},
            {'id':'5104','article':None,'path':'/catalog/sok-004/'},
        ]
        assert saved_membership(tmp_path) == {'001','002'} and stored_prices(reopened) == []
        report = await amwine_scope_report(reopened)
        listing = report[LISTING_SCOPE]
        assert listing['amwine_listing_slots'] == {'rows_read':4,'rows_without_article':2,'reported_rows':4}
        assert listing['unique_products_read'] == 2 and not listing['complete']

        result = await continue_category(reopened, staged)
        cursor = reopened.catalog_queue.get(staged['id'])
        assert api.listings == [1,2,1] and api.cards == ['001','002','003','004']
        assert cursor['status'] == 'complete' and cursor['state']['next_offset'] is None
        assert cursor['state']['am_listing_rows'] == staged['state']['am_listing_rows']
        assert cursor['state']['am_candidates'][-2:] == [
            {'id':'5103','article':article,'path':'/catalog/sok-003/'},
            {'id':'5104','article':None,'path':'/catalog/sok-004/'},
        ]
        assert cursor['state']['am_article_resolution_failures'] == {'5104':'card_article_not_published'}
        source, = reopened._get_snapshot(result['search_id']).results
        offers = {item.metrics['catalog_read']['retailer_article']:item for item in source.offers}
        assert set(offers) == {'001','002',article}
        assert offers[article].id == '9901:5103' and offers[article].price_rub == PRICES['003']
        assert offers[article].store.id == '9901' and offers[article].store_context_verified
        assert stored_prices(reopened) == sorted((key(offer),offer.observed_at,offer.price_rub)
                                                for offer in offers.values())
        passes = saved_passes(tmp_path)
        assert set(passes[LISTING_SCOPE]['ids']) == {'001','002'}
        addressed = passes[PRICE_SCOPE]
        assert set(addressed['ids']) == set(addressed['sku_prices']) == set(addressed['sku_card_observations']) == set(offers)
        report = await amwine_scope_report(reopened)
        assert report[PRICE_SCOPE]['amwine_card_slots'] == {'rows_read':4,'rows_without_article':1,'reported_rows':4}
        assert report[PRICE_SCOPE]['unique_products_read'] == 3 and not report[PRICE_SCOPE]['complete']
        assert all(not row['full_assortment_verified'] for row in report.values())
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('listing_slot', 'error'), [
    (('','',['/catalog/sok-003/']), 'schema_changed'),
    (('5103','',['/catalog/sok-003/','/catalog/sok-004/']), 'schema_changed'),
    (('5101','',['/catalog/sok-003/']), 'page_changed'),
    (('5103','',['/catalog/sok-001/']), 'page_changed'),
], ids=['blank-native-id','ambiguous-path','duplicate-native-id','duplicate-path'])
async def test_amwine_blank_listing_rows_require_unique_native_identity(tmp_path, monkeypatch, listing_slot, error):
    api = AmwineCategoryAPI(SOFT_DRINKS)
    api.listing_slots['003'] = listing_slot
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    engine = Engine(tmp_path)
    try:
        row = await start_amwine_category(engine, 'категория безалкогольные напитки', SOFT_DRINKS)
        result = await continue_category(engine,row)
        cursor = engine.catalog_queue.get(row['id'])
        if error == 'page_changed':
            assert result['status'] == 'index_restarted'
        else:
            assert cursor['last_error'] == error
        assert api.cards == [] and '003' not in saved_membership(tmp_path)
        assert stored_prices(engine) == []
        assert not saved_passes(tmp_path).get(PRICE_SCOPE,{}).get('ids')
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_detail', ['claimed-later-article','different-branch'])
async def test_amwine_unidentified_card_cannot_attach_price_to_other_article_or_branch(tmp_path, monkeypatch, bad_detail):
    api = AmwineCategoryAPI(SOFT_DRINKS)
    api.last_page = ['003','004']
    api.listing_slots['003'] = ('5103','',['/catalog/sok-003/'])
    if bad_detail == 'claimed-later-article':
        api.card_skus['003'] = '004'
    else:
        api.card_failure = 'store'
    monkeypatch.setattr('grocery.amwine.BudgetClient', api.client)
    engine = Engine(tmp_path)
    try:
        row = await start_amwine_category(engine, 'категория безалкогольные напитки', SOFT_DRINKS)
        await continue_category(engine,row)
        addressed = saved_passes(tmp_path)[PRICE_SCOPE]
        cursor = engine.catalog_queue.get(row['id'])
        if bad_detail == 'claimed-later-article':
            assert set(addressed['sku_prices']) == {'001','002','004'}
            assert addressed['sku_card_observations']['004']['native_product_id'] == '5104'
            assert cursor['state']['am_article_resolution_failures'] == {'5103':'card_article_conflict'}
        else:
            assert set(addressed['sku_prices']) == {'001','002'}
            assert cursor['last_error'] == 'store_context_unverified'
            assert cursor['state']['next_offset'] == 2
        assert not {'5103','003'} & set(addressed['ids'])
        assert {price for _,_,price in stored_prices(engine)} <= {99,109,139}
    finally:
        await engine.transport.close()
