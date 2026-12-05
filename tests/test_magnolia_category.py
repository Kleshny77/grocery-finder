import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json

from fastapi import FastAPI
import httpx
import pytest

from grocery.budget import BudgetExceeded
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.magnolia import BASE, Magnolia
from grocery.magnolia_categories import category_target, published_categories, validate_category_window
from grocery.models import SearchRequest
from grocery.shopping_api import install
from tests.test_magnolia import LAST_PAGE, PICKUP_TEST_STORE


ROOT_CATEGORY = '/catalog/moloko_syr_yaytsa/'
PARENT_CATEGORY = ROOT_CATEGORY + 'moloko_slivki_kokteyli/'
CATEGORY = PARENT_CATEGORY + 'moloko/'
OTHER_CATEGORY = PARENT_CATEGORY + 'slivki/'
SINGLE_CATEGORY = ROOT_CATEGORY + 'sgushchennoe_moloko/'
MENU = '/local/templates/mgnl_v2/ajax/catalog-menu.php'
CATEGORY_TITLE = 'Молоко'
SINGLE_CATEGORY_TITLE = 'Сгущенное молоко'
ANCESTRY = [
    {'path': ROOT_CATEGORY, 'title': 'Молоко, сыр, яйца'},
    {'path': PARENT_CATEGORY, 'title': 'Молоко, сливки, коктейли'},
    {'path': CATEGORY, 'title': CATEGORY_TITLE},
]
HEAD = tuple(range(101, 111))
TAIL = (111, 112)
EMPTY_SECTION = ('<div class="m-catalog__empty m-empty"><div class="m-empty__title">Здесь пока пусто</div>'
                 '<p class="m-empty__text">В вашем магазине сейчас нет товаров из этого раздела. '
                 'Загляните в соседние разделы или выберите другой адрес.</p></div>')


def category_menu(*, extra_links=''):
    return (
        f'<nav><ul><li><a class="m-megamenu__root" href="{ROOT_CATEGORY}">{ANCESTRY[0]["title"]}</a><ul>'
        f'<li><a class="m-megamenu__group-title" href="{PARENT_CATEGORY}">{ANCESTRY[1]["title"]}</a><ul>'
        f'<li><a class="m-megamenu__link" href="{CATEGORY}">{CATEGORY_TITLE}</a></li>'
        f'<li><a class="m-megamenu__link" href="{OTHER_CATEGORY}">Сливки</a></li>'
        f'</ul>{extra_links}</li></ul></li></ul></nav>'
    )


def test_magnolia_category_menu_ignores_duplicate_action_link():
    html = category_menu(extra_links=(
        f'<a class="m-section__more" href="{PARENT_CATEGORY}">Все товары раздела</a>'
        f'<a class="m-btn m-btn--primary" href="{ROOT_CATEGORY}">Перейти в раздел</a>'
    ))
    menu = published_categories(html)
    assert menu == {**{entry['path']: entry['title'] for entry in ANCESTRY}, OTHER_CATEGORY: 'Сливки'}
    assert category_target(CATEGORY_TITLE, menu) == {
        'path': CATEGORY, 'title': CATEGORY_TITLE, 'path_titles': ANCESTRY,
    }


def test_magnolia_category_menu_rejects_conflicting_published_labels():
    html = category_menu(extra_links=f'<a class="m-megamenu__link" href="{CATEGORY}">Сливки</a>')
    with pytest.raises(ValueError, match='^category_menu_changed$'):
        published_categories(html)


def category_page(ids, *, price, store=9, navigation=LAST_PAGE, count=None, title=CATEGORY_TITLE, native_id=None):
    state = json.dumps({'hasStore': True, 'store': {'id': store}, 'pickup': True, 'regionId': 99})
    cards = ''.join(
        f'<article data-m-product="{sku}" data-price="{price}" data-measure="шт">'
        f'<a class="m-card__title" href="/catalog/moloko_{sku}/">Молоко {sku} 900 г</a></article>'
        for sku in ids
    )
    heading = f'<h1>{title}</h1>'
    if count is not None:
        heading = f'<div class="m-page-head">{heading}<span class="m-page-head__count">{count}</span></div>'
    marker = (f'<div class="m-catalog__kea" id="kea-marker-category-id" hidden>{native_id}</div>'
              if native_id is not None else '')
    return f'{heading}<script id="mgnl-state">{state}</script>{marker}{cards}{navigation}'


def test_magnolia_count_belongs_to_the_matching_category_heading():
    unrelated = '<div class="m-page-head"><span class="m-page-head__count">4 товара</span></div>'
    page = category_page(range(1, 5), price=91, navigation='') + unrelated
    with pytest.raises(ValueError, match='^category_pagination_unverified$'):
        validate_category_window(page, url=BASE + CATEGORY, path=CATEGORY, title=CATEGORY_TITLE, page=1)


@pytest.mark.parametrize(('page_number','ids','count','native_id','navigation'), [
    (2, (), None, 394, ''),
    (1, (101,), None, 394, ''),
    (1, (), '1 товар', 394, ''),
    (1, (), None, None, ''),
    (1, (), None, 394, f'<link rel="next" href="{CATEGORY}?PAGEN_1=2">'),
])
def test_published_empty_section_rejects_conflicting_signals(page_number, ids, count, native_id, navigation):
    html = category_page(ids, price=91, count=count, native_id=native_id, navigation=navigation + EMPTY_SECTION)
    url = BASE + CATEGORY + ('?PAGEN_1=2' if page_number == 2 else '')

    with pytest.raises(ValueError, match='^category_pagination_context_changed$'):
        validate_category_window(html, url=url, path=CATEGORY, title=CATEGORY_TITLE, page=page_number)


def test_generic_empty_page_without_the_store_statement_is_still_unknown():
    html = category_page((), price=91, native_id=394, navigation=EMPTY_SECTION.replace(
        'В вашем магазине сейчас нет товаров из этого раздела.', 'Результаты временно не отображаются.'))

    with pytest.raises(ValueError, match='^category_pagination_unverified$'):
        validate_category_window(html, url=BASE + CATEGORY, path=CATEGORY, title=CATEGORY_TITLE, page=1)


def category_context_response(request, *, menu_html=None):
    assert request.url.host == 'shop.mgnl.ru'
    path = request.url.path
    if path.endswith('/delivery.php'):
        assert request.method == 'POST'
        return httpx.Response(200, text='"STORES":' + json.dumps([PICKUP_TEST_STORE]))
    if path == '/':
        assert request.method == 'GET'
        return httpx.Response(200, text=f'<div id="mgnl-megamenu" data-src="{MENU}?view=mega&amp;v=1.0.4"></div>')
    if path == MENU:
        assert request.method == 'GET' and dict(request.url.params) == {'view': 'mega', 'v': '1.0.4'}
        return httpx.Response(200, text=menu_html if menu_html is not None else category_menu())
    if path.endswith('/regionality.php'):
        assert request.method == 'POST' and request.url.params['action'] == '9'
        return httpx.Response(200, text="$.cookie('current_region', 99,")
    return None


def category_request(selector):
    return SearchRequest.model_validate({
        'sources': ['magnolia'], 'query': f'категория {selector}', 'per_source_limit': 10,
        'location': {'latitude': 55.8, 'longitude': 37.7, 'radius_m': 100},
    })


@asynccontextmanager
async def category_api(engine):
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
            yield api
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()


async def continue_category(api, row):
    async def submit():
        reply = (await api.post('/api/catalog-queue/continue', json={
            'queue_id': row['id'], 'expected_last_attempt': row['last_attempt'], 'max_pages': 1,
        })).raise_for_status().json()
        while reply.get('status') == 'running':
            polled = await api.get(f"/api/catalog-queue/jobs/{reply['job_id']}")
            reply = polled.raise_for_status().json()
        return reply

    return await asyncio.wait_for(submit(), timeout=10)


def next_page(path, number):
    return f'<link rel="next" href="{path}?PAGEN_1={number}">'


def stored_prices(engine):
    with engine.price_history.connect() as db:
        return db.execute('SELECT identity, observed, price FROM prices ORDER BY identity, observed').fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize(('selector', 'fault', 'expected_status'), [
    (CATEGORY, None, None),
    (CATEGORY_TITLE, None, None),
    (CATEGORY, 'other_category', 'pagination_context_changed'),
    (CATEGORY, 'changed_variant', 'index_restarted'),
    (CATEGORY, 'wrong_branch', 'context_unverified'),
    (CATEGORY, 'overlap', 'overlapping_pages'),
    (CATEGORY, 'local_budget', 'request_budget'),
    (CATEGORY, 'publisher_pause', 'rate_limited'),
])
async def test_magnolia_category_continues_saved_api_queue(tmp_path, monkeypatch, selector, fault, expected_status):
    listing_reads = []
    menu_reads = []
    selections = []
    resumed = False
    stamp = datetime.now(timezone.utc)
    head_stamp = (stamp - timedelta(seconds=10)).isoformat()
    tail_stamp = stamp.isoformat()

    def upstream(request):
        path = request.url.path
        if response := category_context_response(request):
            if path == MENU:
                menu_reads.append(path)
            if path.endswith('/regionality.php'):
                selections.append(request.url.params['action'])
            return response
        assert request.method == 'GET' and path == CATEGORY
        params = dict(request.url.params)
        assert params in ({}, {'PAGEN_1': '2'})
        page = int(params.get('PAGEN_1', '1'))
        listing_reads.append(page)
        if page == 1:
            body = category_page(HEAD, price=119 if resumed else 91, navigation=next_page(CATEGORY, 2))
            if resumed and fault == 'changed_variant':
                body = body.replace('Молоко 101 900 г', 'Молоко 101 950 г')
            return httpx.Response(200, text=body)
        if fault == 'local_budget':
            raise BudgetExceeded
        if fault == 'publisher_pause':
            return httpx.Response(429, headers={'Retry-After': '3600'})
        ids = (HEAD[-1], TAIL[-1]) if fault == 'overlap' else TAIL
        navigation = next_page(OTHER_CATEGORY, 3) if fault == 'other_category' else LAST_PAGE
        return httpx.Response(200, text=category_page(
            ids, price=114, store=21 if fault == 'wrong_branch' else 9, navigation=navigation))

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    monkeypatch.setattr('grocery.magnolia.now', lambda: tail_stamp if resumed else head_stamp)
    request = category_request(selector)
    original = Engine(tmp_path)
    try:
        response = await original.search(request)
        assert response['search_id'] and listing_reads == [1]
        saved, = original.catalog_queue.rows()
        original_prices = stored_prices(original)
        assert len(original_prices) == 10
        assert all(row[1:] == (head_stamp, 91) for row in original_prices)
    finally:
        await original.transport.close()

    resumed = True
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            row, = (await api.get('/api/catalog-queue')).raise_for_status().json()['cursors']
            assert row['id'] == saved['id'] and row['status'] == 'pending'
            assert row['state']['scope'] == 'published_product_category' and row['state']['next_page'] == 2
            assert row['state']['magnolia_category'] == {
                'path': CATEGORY, 'title': CATEGORY_TITLE, 'path_titles': ANCESTRY,
            }
            assert set(row['seen_ids']) == set(map(str, HEAD))

            result = await continue_category(api, row)
            depth, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        cursor = engine.catalog_queue.get(row['id'])
        if fault == 'changed_variant':
            assert listing_reads == [1, 1] and result['status'] == expected_status
            assert cursor['state']['next_page'] == 1 and cursor['seen_ids'] == []
            assert not depth['end_reached'] and depth['unique_products_read'] == 0
            assert stored_prices(engine) == original_prices
            return
        assert listing_reads == [1, 1, 2] and len(menu_reads) == 2 and selections == ['9', '9']
        assert depth['store']['id'] == '9' and depth['scope'] == 'published_product_category'
        assert depth['published_category'] == row['state']['magnolia_category']
        assert depth['total'] is None and depth['percent'] is None and depth['complete'] is False
        assert depth['full_assortment_verified'] is False and cursor['full_assortment_verified'] is False
        assert depth['end_reached'] is (fault is None)
        count = len(HEAD) if fault else len(HEAD) + len(TAIL)
        assert depth['unique_products_read'] == count
        assert depth['sku_price_observations']['with_saved_price_evidence'] == count
        prices = stored_prices(engine)
        assert [price for price in prices if price[1] == head_stamp] == original_prices
        if fault:
            assert result['status'] == expected_status
            assert cursor['state']['next_page'] == 2 and set(cursor['seen_ids']) == set(map(str, HEAD))
            assert prices == original_prices
            if fault == 'local_budget':
                assert cursor['status'] == 'pending' and cursor['last_error'] is None
                assert cursor['retry_after'] == 0 and 'read_failure' not in result
            else:
                assert cursor['last_error'] == expected_status
            if fault == 'publisher_pause':
                failure = result['read_failure']
                assert failure == cursor['state']['read_failure']
                assert failure['http_status'] == 429 and failure['code'] == 'rate_limited'
                assert cursor['status'] == 'paused' and cursor['retry_after'] == failure['retry_after']
                assert cursor['retry_after'] >= cursor['last_attempt'] + 3590
        else:
            assert result['continuation']['pages_read'] == 1 and cursor['status'] == 'complete'
            assert cursor['state']['next_page'] is None
            assert set(cursor['seen_ids']) == set(map(str, HEAD + TAIL))
            assert [(observed, price) for _, observed, price in prices if observed != head_stamp] == [
                (tail_stamp, 114), (tail_stamp, 114),
            ]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('page_sizes', 'total', 'matches'), [
    pytest.param((24, 15), 39, True, id='two-matching-pages'),
    pytest.param((4,), 4, True, id='matching-single-page-without-pager'),
    pytest.param((24, 14), 39, False, id='terminal-count-mismatch'),
])
async def test_magnolia_category_completion_uses_published_count(tmp_path, monkeypatch, page_sizes, total, matches):
    single = len(page_sizes) == 1
    path = SINGLE_CATEGORY if single else CATEGORY
    title = SINGLE_CATEGORY_TITLE if single else CATEGORY_TITLE
    native_id = 377 if single else 394
    count_text = '4 товара' if single else '39 товаров'
    menu = category_menu(extra_links=(
        f'<a class="m-megamenu__link" href="{SINGLE_CATEGORY}">{SINGLE_CATEGORY_TITLE}</a>'))
    listing_reads = []

    def upstream(request):
        if response := category_context_response(request, menu_html=menu):
            return response
        assert request.method == 'GET' and request.url.path == path
        params = dict(request.url.params)
        assert params == {} or not single and params == {'PAGEN_1': '2'}
        page = int(params.get('PAGEN_1', '1'))
        listing_reads.append(page)
        start = 101 + sum(page_sizes[:page - 1])
        ids = range(start, start + page_sizes[page - 1])
        navigation = '' if single else LAST_PAGE
        if not single and page == 1:
            navigation = next_page(path, 2)
        return httpx.Response(200, text=category_page(
            ids, price=91, title=title, native_id=native_id, count=count_text, navigation=navigation))

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(upstream), follow_redirects=True))
    engine = Engine(tmp_path)
    try:
        await engine.search(category_request(path))
        assert listing_reads == [1]
        saved, = engine.catalog_queue.rows()
        if not single:
            assert saved['status'] == 'pending' and saved['remaining_rows'] == 15
            assert saved['state']['total_index_hits'] == 39
    finally:
        await engine.transport.close()

    reopened = Engine(tmp_path)
    try:
        async with category_api(reopened) as api:
            if not single:
                result = await continue_category(api, saved)
            depth, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        cursor = reopened.catalog_queue.get(saved['id'])
        assert listing_reads == ([1] if single else [1, 1, 2])
        assert depth['store']['id'] == '9' and depth['scope'] == 'published_product_category'
        assert depth['published_category']['path'] == path
        assert depth['published_category']['native_category_id'] == native_id
        assert depth['total'] == total and depth['full_assortment_verified'] is False
        assert cursor['full_assortment_verified'] is False
        assert depth['end_reached'] is matches and depth['complete'] is matches
        expected = total if matches else 24
        assert depth['unique_products_read'] == expected
        assert depth['sku_price_observations']['with_saved_price_evidence'] == expected
        assert len(stored_prices(reopened)) == expected
        if matches:
            assert depth['percent'] == 100 and cursor['status'] == 'complete'
        else:
            assert depth['percent'] < 100 and cursor['remaining_rows'] == 15
            assert result['status'] == cursor['last_error'] == 'category_count_mismatch'
            assert cursor['state']['next_page'] == 2
    finally:
        await reopened.transport.close()
