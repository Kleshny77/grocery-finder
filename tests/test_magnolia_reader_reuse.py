from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from grocery.budget import Budget, BudgetClient, current_budget
from grocery.magnolia import BASE, Magnolia
from grocery.magnolia_categories import category_target, published_categories
from grocery.models import SearchRequest, Store
from tests.test_magnolia_category import (CATEGORY, CATEGORY_TITLE, MENU, OTHER_CATEGORY,
                                         category_context_response, category_menu, category_page, next_page)


STORE = Store(id='9', name='Магнолия', address='Москва, Тестовая улица, 9',
              latitude=55.8, longitude=37.7)
MENU_ROWS = published_categories(category_menu())


def state(path, **changes):
    result = {'source': 'magnolia', 'sales_channel': 'direct', 'scope': 'published_product_category',
              'query': path, 'store': STORE.model_dump(), 'magnolia_category': category_target(path, MENU_ROWS),
              'page': 1, 'next_page': 1, 'page_url': BASE + path, 'next_url': BASE + path, 'product_ids': []}
    result.update(changes)
    return result


async def read(reader, cursor):
    reader.continuation_state = cursor
    return await reader.read_catalog(SearchRequest(query=cursor['query'], sources=['magnolia'],
        location={'latitude': 55.8, 'longitude': 37.7, 'radius_m': 100}))


class Source:
    def __init__(self):
        self.calls = []
        self.fault = None

    def handle(self, request):
        self.calls.append((request.method, request.url.path, dict(request.url.params)))
        if response := category_context_response(request):
            return response
        path, params = request.url.path, dict(request.url.params)
        assert path in {CATEGORY, OTHER_CATEGORY} and request.method == 'GET'
        if path == OTHER_CATEGORY:
            if self.fault == 'access':
                return httpx.Response(403)
            body = category_page((201,), price=92, count='1 товар', native_id=395, navigation='',
                                 title='Другая категория' if self.fault == 'heading' else 'Сливки',
                                 store=10 if self.fault == 'branch' else 9)
            if self.fault == 'region':
                body = body.replace('"regionId": 99', '"regionId": 100')
        elif params.get('PAGEN_1') == '2':
            body = category_page((103,), price=93, count='3 товара', native_id=394, navigation='')
        else:
            ids = (102, 101) if self.fault == 'boundary' else (101, 102)
            body = category_page(ids, price=91, count='3 товара', native_id=394,
                                 title=CATEGORY_TITLE, navigation=next_page(CATEGORY, 2))
        return httpx.Response(200, text=body)


@pytest.mark.asyncio
async def test_two_categories_reuse_whole_menu_and_pickup_but_recheck_saved_boundary():
    source, budget = Source(), Budget(8)
    token = current_budget.set(budget)
    try:
        async with BudgetClient(base_url=BASE, transport=httpx.MockTransport(source.handle)) as client:
            reader = Magnolia(SimpleNamespace(), continuation_client=client)
            first = await read(reader, state(CATEGORY))
            opening, = first.browser_evidence['pagination']
            assert first.error_code is None and budget.used == 5
            other = await read(reader, state(OTHER_CATEGORY))
            assert other.error_code is None and [offer.catalog_product_id for offer in other.offers] == ['201']
            assert budget.used == 6 and reader.category == category_target(OTHER_CATEGORY, MENU_ROWS)
            tail = await read(reader, opening | {'seen_ids': opening['product_ids']})
            assert tail.error_code is None and [offer.catalog_product_id for offer in tail.offers] == ['103']
            assert tail.browser_evidence['pagination'][0]['next_page'] is None
            assert budget.used == 8 and reader.category == category_target(CATEGORY, MENU_ROWS)
            assert reader.category_menu == MENU_ROWS
    finally:
        current_budget.reset(token)
    assert sum(path == '/' for _, path, _ in source.calls) == 1
    assert sum(path == MENU for _, path, _ in source.calls) == 1
    assert sum(path.endswith('/delivery.php') for _, path, _ in source.calls) == 1
    assert sum(path.endswith('/regionality.php') for _, path, _ in source.calls) == 1
    assert [(path, params) for _, path, params in source.calls if path in {CATEGORY, OTHER_CATEGORY}] == [
        (CATEGORY, {}), (OTHER_CATEGORY, {}), (CATEGORY, {}), (CATEGORY, {'PAGEN_1': '2'})]


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['id', 'address', 'coordinates', 'title', 'lineage'])
async def test_shared_reader_rejects_foreign_branch_or_divergent_category_without_requests(fault):
    source = Source()
    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(source.handle)) as client:
        reader = Magnolia(SimpleNamespace(), continuation_client=client)
        assert (await read(reader, state(CATEGORY))).error_code is None
        before, cookies = list(source.calls), dict(client.cookies)
        selected = reader.pickup
        candidate = state(OTHER_CATEGORY)
        if fault == 'id':
            candidate['store']['id'] = '10'
        elif fault == 'address':
            candidate['store']['address'] = 'Другая улица, 9'
        elif fault == 'coordinates':
            candidate['store']['latitude'] += .1
        else:
            candidate['magnolia_category'] = deepcopy(candidate['magnolia_category'])
            if fault == 'title':
                candidate['magnolia_category']['title'] = 'Сыр'
            else:
                candidate['magnolia_category']['path_titles'][0]['title'] = 'Другой родитель'
        rejected = await read(reader, candidate)
        assert rejected.error_code == ('category_context_changed' if fault in {'title', 'lineage'} else 'context_unverified')
        assert not rejected.offers and not rejected.catalog_price_evidence
        assert source.calls == before and dict(client.cookies) == cookies
        assert reader.pickup is selected and reader.category == category_target(CATEGORY, MENU_ROWS)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['branch', 'region', 'heading', 'access'])
async def test_cached_menu_does_not_replace_each_new_page_context_check(fault):
    source = Source()
    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(source.handle)) as client:
        reader = Magnolia(SimpleNamespace(), continuation_client=client)
        assert (await read(reader, state(CATEGORY))).error_code is None
        count = len(source.calls)
        source.fault = fault
        rejected = await read(reader, state(OTHER_CATEGORY))
        assert rejected.error_code == {'branch': 'context_unverified', 'region': 'context_unverified',
                                       'heading': 'context_unverified', 'access': 'http_forbidden'}[fault]
        assert not rejected.offers and not rejected.catalog_price_evidence
        assert len(source.calls) == count + 1 and source.calls[-1][1] == OTHER_CATEGORY


@pytest.mark.asyncio
async def test_reused_reader_still_rejects_changed_previous_page_before_reading_tail():
    source = Source()
    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(source.handle)) as client:
        reader = Magnolia(SimpleNamespace(), continuation_client=client)
        first = await read(reader, state(CATEGORY))
        opening, = first.browser_evidence['pagination']
        await read(reader, state(OTHER_CATEGORY))
        count = len(source.calls)
        source.fault = 'boundary'
        rejected = await read(reader, opening | {'seen_ids': opening['product_ids']})
        assert rejected.error_code == 'page_changed' and not rejected.offers
        assert len(source.calls) == count + 1 and source.calls[-1][1:] == (CATEGORY, {})


@pytest.mark.asyncio
async def test_single_reader_keeps_existing_first_category_request_budget():
    source, budget = Source(), Budget(4)
    token = current_budget.set(budget)
    try:
        async with BudgetClient(base_url=BASE, transport=httpx.MockTransport(source.handle)) as client:
            reader = Magnolia(SimpleNamespace(), continuation_client=client)
            rejected = await read(reader, state(CATEGORY))
            assert rejected.error_code == 'request_budget' and not rejected.offers
            assert budget.used == 4 and len(source.calls) == 4
            assert not any(path in {CATEGORY, OTHER_CATEGORY} for _, path, _ in source.calls)
    finally:
        current_budget.reset(token)
