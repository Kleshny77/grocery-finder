import asyncio
import time

import httpx
import pytest

from grocery.engine import Engine
from grocery.magnolia import SELECTOR, Magnolia
from grocery.magnolia_categories import BASE, category_targets
from tests.test_magnolia_category import (CATEGORY, CATEGORY_TITLE, EMPTY_SECTION, MENU as MENU_PATH, OTHER_CATEGORY,
                                          PARENT_CATEGORY, ROOT_CATEGORY, category_api, category_context_response, category_menu,
                                          category_page, category_request, continue_category, next_page, stored_prices)


DAIRY = '/catalog/dairy/'
MILK = DAIRY + 'milk/'
KEFIR = DAIRY + 'kefir/'
DRINKS = '/catalog/drinks/'
DRY_MILK = DRINKS + 'dry_milk/'
MENU = {DAIRY: 'Молочные продукты', MILK: 'Молоко', KEFIR: 'Кефир',
        DRINKS: 'Напитки', DRY_MILK: 'Сухое молоко'}


def test_magnolia_category_plan_deduplicates_paths_in_requested_order():
    selected = category_targets(['Кефир', BASE + KEFIR, 'категория Молоко', MILK, DAIRY], MENU)
    assert tuple(category['path'] for category in selected) == (KEFIR, MILK, DAIRY)
    assert selected[1]['path_titles'] == [
        {'path': DAIRY, 'title': 'Молочные продукты'}, {'path': MILK, 'title': 'Молоко'},
    ]


@pytest.mark.parametrize('selector', ['/catalog/unknown/', 'молочных', 'https://other.example' + MILK])
def test_magnolia_category_plan_requires_every_selector_in_menu(selector):
    with pytest.raises(ValueError, match='^category_not_in_published_menu$'):
        category_targets([MILK, selector, KEFIR], MENU)


def test_magnolia_category_plan_rejects_ambiguous_names_even_after_exact_selection():
    menu = {**MENU, DRY_MILK: MENU[MILK]}
    with pytest.raises(ValueError, match='^category_title_ambiguous$'):
        category_targets([MILK, 'Молоко'], menu)


async def submit_magnolia_plan(api, selectors=None, *, all_published=False):
    location = category_request(CATEGORY).location.model_dump(mode='json')
    plan = {'store_id': '9', 'location': location, 'all_published': all_published}
    if selectors is not None:
        plan['selectors'] = selectors
    async with asyncio.timeout(10):
        reply = (await api.post('/api/catalog-queue/continue', json={
            'magnolia_categories': plan,
        })).raise_for_status().json()
        while reply.get('status') == 'running':
            polled = await api.get(f"/api/catalog-queue/jobs/{reply['job_id']}")
            reply = polled.raise_for_status().json()
        return reply


@pytest.mark.asyncio
@pytest.mark.parametrize('actual_store', [9, 43])
async def test_magnolia_queues_zero_only_for_the_verified_pickup_branch(tmp_path, monkeypatch, actual_store):
    def upstream(request):
        if response := category_context_response(request):
            return response
        assert request.url.path == CATEGORY and not request.url.query
        page = category_page((), price=0, store=actual_store, native_id=394, navigation=EMPTY_SECTION)
        return httpx.Response(200, text=page)

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            plan = await submit_magnolia_plan(api, [CATEGORY])
            ident = plan['categories'][0]['queue_id']
            result = await continue_category(api, engine.catalog_queue.get(ident))
            passes = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']

        row = engine.catalog_queue.get(ident)
        assert stored_prices(engine) == []
        if actual_store == 9:
            assert result['continuation']['pages_read'] == 1 and row['status'] == 'complete'
            pass_, = passes
            assert pass_['total'] == pass_['unique_products_read'] == 0
            assert pass_['complete'] and pass_['end_reached'] and not pass_['full_assortment_verified']
            assert pass_['published_category']['native_category_id'] == 394
        else:
            assert result['status'] == 'context_unverified' and row['status'] == 'paused'
            assert passes == []
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_can_queue_navigation_without_claiming_unread_branch_assortment(tmp_path, monkeypatch):
    calls = []

    def upstream(request):
        calls.append(request.url.path)
        if response := category_context_response(request):
            return response
        assert request.url.path == CATEGORY and not request.url.query
        return httpx.Response(200, text=category_page((), price=0, native_id=394, navigation=EMPTY_SECTION))

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            invalid = {'store_id': '9', 'location': category_request(CATEGORY).location.model_dump()}
            for selection in ({}, {'selectors': [CATEGORY], 'all_published': True}):
                reply = await api.post('/api/catalog-queue/continue', json={'magnolia_categories': invalid | selection})
                assert reply.status_code == 422
            assert calls == []

            planned = await submit_magnolia_plan(api, all_published=True)
            assert planned['status'] == 'categories_queued' and planned['published_navigation_count'] == 4
            assert planned['full_assortment_verified'] is False
            assert calls == [SELECTOR + 'delivery.php', '/', MENU_PATH]
            ids = {item['path']:item['queue_id'] for item in planned['categories']}
            assert set(ids) == {ROOT_CATEGORY, PARENT_CATEGORY, CATEGORY, OTHER_CATEGORY}
            before = (await api.get('/api/catalog-progress', params={'magnolia_store_id':'9'})).raise_for_status().json()
            assert before['passes'] == []
            assert before['magnolia_menu']['scope'] == 'published_network_navigation'
            assert before['magnolia_menu']['registered_categories'] == 4
            assert before['magnolia_menu']['completed_fresh_categories'] == 0

            result = await continue_category(api, engine.catalog_queue.get(ids[CATEGORY]))
            assert result['continuation']['pages_read'] == 1
            repeated = await submit_magnolia_plan(api, all_published=True)
            assert {item['path']:item['queue_id'] for item in repeated['categories']} == ids
            assert not any(item['created'] for item in repeated['categories'])
        assert len(engine.catalog_queue.rows()) == 4
        reopened = Engine(tmp_path)
        try:
            async with category_api(reopened) as api:
                after = (await api.get('/api/catalog-progress', params={'magnolia_store_id':'9'})).raise_for_status().json()
                assert after['magnolia_menu']['published_navigation_count'] == 4
                assert after['magnolia_menu']['registered_categories'] == 4
                assert after['magnolia_menu']['completed_fresh_categories'] == 1
                assert after['magnolia_menu']['navigation_sha256'] == before['magnolia_menu']['navigation_sha256']
                assert after['magnolia_menu']['full_assortment_verified'] is False
        finally:
            await reopened.transport.close()
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_renamed_section_restarts_its_cursor_and_keeps_price_history(tmp_path, monkeypatch):
    title = CATEGORY_TITLE
    category_reads = []

    def upstream(request):
        menu = category_menu().replace(f'>{CATEGORY_TITLE}</a>', f'>{title}</a>')
        if response := category_context_response(request, menu_html=menu):
            return response
        assert request.url.path == CATEGORY and not request.url.query
        category_reads.append(title)
        sku = 101 if title == CATEGORY_TITLE else 102
        return httpx.Response(200, text=category_page((sku,), price=90, count='1 товар', title=title, native_id=394))

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            plan = await submit_magnolia_plan(api, all_published=True)
            ids = {item['path']:item['queue_id'] for item in plan['categories']}
            first = await continue_category(api, engine.catalog_queue.get(ids[CATEGORY]))
            assert first['continuation']['pages_read'] == 1
            completed = engine.catalog_queue.get(ids[CATEGORY])
            other = engine.catalog_queue.get(ids[OTHER_CATEGORY])
            original_prices = stored_prices(engine)
            assert completed['status'] == 'complete' and completed['seen_ids'] == ['101']

            title = 'Молоко питьевое'
            renamed = await submit_magnolia_plan(api, all_published=True)
            assert {item['path']:item['queue_id'] for item in renamed['categories']} == ids
            assert all(not item['created'] for item in renamed['categories'])
            current = engine.catalog_queue.get(ids[CATEGORY])
            assert current['status'] == 'pending' and current['seen_ids'] == []
            assert current['state']['magnolia_category']['title'] == title
            assert current['state']['next_page'] == 1
            assert engine.catalog_queue.get(ids[OTHER_CATEGORY]) == other
            assert stored_prices(engine) == original_prices and len(category_reads) == 1
            progress = (await api.get('/api/catalog-progress', params={'magnolia_store_id':'9'})).raise_for_status().json()
            assert progress['magnolia_menu']['registered_categories'] == 4
            assert progress['magnolia_menu']['completed_fresh_categories'] == 0

            stale = await continue_category(api, completed)
            assert stale['status'] == 'cursor_already_advanced' and category_reads == [CATEGORY_TITLE]
            again = await continue_category(api, current)
            assert again['continuation']['pages_read'] == 1
            reread = engine.catalog_queue.get(ids[CATEGORY])
            assert reread['status'] == 'complete' and reread['seen_ids'] == ['102']
            assert all(price in stored_prices(engine) for price in original_prices)
            assert category_reads == [CATEGORY_TITLE, title]
            assert len(stored_prices(engine)) == 2
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_category_plan_queues_and_reads_independent_categories(tmp_path, monkeypatch):
    calls = []
    pages = {
        CATEGORY: {'ids': range(101, 105), 'price': 91, 'title': CATEGORY_TITLE, 'native_id': 394, 'count': '4 товара'},
        OTHER_CATEGORY: {'ids': range(201, 203), 'price': 113, 'title': 'Сливки', 'native_id': 395, 'count': '2 товара'},
    }
    selectors = [CATEGORY_TITLE, OTHER_CATEGORY, CATEGORY]
    planning_calls = [('POST', SELECTOR + 'delivery.php'), ('GET', '/'), ('GET', MENU_PATH)]

    def upstream(request):
        path = request.url.path
        calls.append((request.method, path))
        if response := category_context_response(request):
            return response
        assert request.method == 'GET' and not request.url.query and path in pages
        return httpx.Response(200, text=category_page(**pages[path], navigation=''))

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            async def queued_rows():
                rows = (await api.get('/api/catalog-queue')).raise_for_status().json()['cursors']
                return {row['id']: row for row in rows}

            plan = await submit_magnolia_plan(api, selectors)
            assert calls == planning_calls and plan['status'] == 'categories_queued' and plan['store_id'] == '9'
            first, second = plan['categories']
            first_id, second_id = first['queue_id'], second['queue_id']
            assert first_id != second_id
            assert [(item['path'], item['title'], item['created'], item['status']) for item in (first, second)] == [
                (CATEGORY, CATEGORY_TITLE, True, 'pending'), (OTHER_CATEGORY, 'Сливки', True, 'pending'),
            ]
            initial = await queued_rows()
            assert initial.keys() == {first_id, second_id}
            assert all(row['pages_read'] == 0 and not row['seen_ids'] for row in initial.values())
            assert stored_prices(engine) == []

            calls.clear()
            rejected = await submit_magnolia_plan(api, [ROOT_CATEGORY, '/catalog/unknown/'])
            assert calls == planning_calls
            assert rejected['status'] == 'category_not_in_published_menu' and 'categories' not in rejected
            assert await queued_rows() == initial

            result = await continue_category(api, initial[first_id])
            assert result['continuation']['pages_read'] == 1
            after_first = await queued_rows()
            assert after_first[first_id]['status'] == 'complete' and after_first[second_id] == initial[second_id]
            first_prices = stored_prices(engine)
            assert len(first_prices) == 4 and all(row[2] == 91 for row in first_prices)

            calls.clear()
            repeated = await submit_magnolia_plan(api, selectors)
            assert calls == planning_calls and repeated['status'] == 'categories_queued'
            assert [(item['queue_id'], item['created'], item['status']) for item in repeated['categories']] == [
                (first_id, False, 'complete'), (second_id, False, 'pending'),
            ]
            assert await queued_rows() == after_first and stored_prices(engine) == first_prices

            result = await continue_category(api, after_first[second_id])
            assert result['continuation']['pages_read'] == 1
            passes = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
            finished = await queued_rows()
        assert calls.count(('GET', OTHER_CATEGORY)) == 1 and ('GET', CATEGORY) not in calls
        progress = {row['published_category']['path']: row for row in passes}
        assert progress.keys() == pages.keys()
        assert finished[first_id] == after_first[first_id] and finished[second_id]['status'] == 'complete'
        for plan_row in (first, second):
            path = plan_row['path']
            depth = progress[path]
            ids = pages[path]['ids']
            assert set(finished[plan_row['queue_id']]['seen_ids']) == set(map(str, ids))
            assert depth['unique_products_read'] == depth['total'] == len(ids)
            assert depth['complete'] and depth['percent'] == 100 and not depth['full_assortment_verified']
            assert depth['sku_price_observations']['with_saved_price_evidence'] == len(ids)
        final_prices = stored_prices(engine)
        assert [row for row in final_prices if row[2] == 91] == first_prices
        assert [row[2] for row in final_prices if row[2] != 91] == [113, 113]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_category_plan_reuses_search_cursor_saved_by_title(tmp_path, monkeypatch):
    calls = []
    ids = range(101, 105)

    def upstream(request):
        path = request.url.path
        calls.append((request.method, path))
        if response := category_context_response(request):
            return response
        assert request.method == 'GET' and path == CATEGORY and not request.url.query
        page = category_page(ids, price=91, count='5 товаров', native_id=394, navigation=next_page(CATEGORY, 2))
        return httpx.Response(200, text=page)

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    request = category_request(CATEGORY_TITLE)
    engine = Engine(tmp_path)
    try:
        await engine.search(request)
        original, = engine.catalog_queue.rows()
        original_prices = stored_prices(engine)
        assert original['state']['query'] == request.query
        assert original['state']['next_page'] == 2 and original['remaining_rows'] == 1
        assert original['seen_ids'] == list(map(str, ids)) and len(original_prices) == 4

        calls.clear()
        async with category_api(engine) as api:
            plan = await submit_magnolia_plan(api, [CATEGORY, OTHER_CATEGORY])
            rows = (await api.get('/api/catalog-queue')).raise_for_status().json()['cursors']
        assert calls == [('POST', SELECTOR + 'delivery.php'), ('GET', '/'), ('GET', MENU_PATH)]
        assert plan['status'] == 'categories_queued'
        reused, created = plan['categories']
        assert reused == {'path': CATEGORY, 'title': CATEGORY_TITLE, 'created': False,
                          'status': 'pending', 'queue_id': original['id']}
        assert created['path'] == OTHER_CATEGORY and created['created'] is True
        assert len(rows) == 2 and engine.catalog_queue.get(original['id']) == original
        new_row = engine.catalog_queue.get(created['queue_id'])
        assert new_row['status'] == 'pending' and new_row['pages_read'] == 0
        assert stored_prices(engine) == original_prices
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_category_plan_respects_publisher_pause_after_restart(tmp_path, monkeypatch):
    calls = []

    def upstream(request):
        path = request.url.path
        calls.append((request.method, path))
        if path == '/':
            return httpx.Response(429, headers={'Retry-After': '3600'})
        assert path == SELECTOR + 'delivery.php'
        return category_context_response(request)

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            limited = await submit_magnolia_plan(api, [CATEGORY])
        assert limited['status'] == 'rate_limited'
        failure = limited['read_failure']
        assert failure['code'] == 'rate_limited' and failure['http_status'] == 429
        deadline = failure['retry_after']
        assert deadline >= time.time() + 3590
        assert calls == [('POST', SELECTOR + 'delivery.php'), ('GET', '/')]
        assert engine.catalog_queue.rows() == []
    finally:
        await engine.transport.close()

    calls.clear()
    reopened = Engine(tmp_path)
    try:
        async with category_api(reopened) as api:
            paused = await submit_magnolia_plan(api, [OTHER_CATEGORY])
        assert paused['status'] == 'backoff' and paused['retry_after'] == deadline
        assert calls == [] and reopened.catalog_queue.rows() == []
    finally:
        await reopened.transport.close()
