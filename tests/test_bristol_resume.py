import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from grocery.background_worker import CatalogHTTPError
from grocery.bristol import Bristol
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key
from grocery.shopping_api import install


async def continue_bristol(engine, saved, *, max_pages=2):
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            async def submit():
                body = {'queue_id': saved['id'], 'expected_last_attempt': saved['last_attempt'],
                        'max_pages': max_pages, 'max_requests': 12, 'budget_seconds': 25}
                state = (await client.post('/api/catalog-queue/continue', json=body)).raise_for_status().json()
                job_id = state['job_id']
                while state.get('status') == 'running':
                    state = (await client.get(f'/api/catalog-queue/jobs/{job_id}')).raise_for_status().json()
                return state

            return await asyncio.wait_for(submit(), timeout=10)
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['unchanged', 'reordered', 'replaced'])
async def test_bristol_queue_resumes_persisted_search_pages(tmp_path, monkeypatch, boundary):
    shop = {
        'number': '900001', 'id': 990001, 'community_id': 12, 'name': 'Москва, Тестовая улица, 9',
        'lat': 55.8, 'lon': 37.75, 'store_status': 'opened',
    }
    request = SearchRequest(
        query='кола', sources=['bristol'], per_source_limit=10,
        location={'address': shop['name'], 'latitude': shop['lat'], 'longitude': shop['lon'],
                  'radius_m': 100, 'source': 'test'},
    )
    hidden_sku = 1002
    old_last_sku = '1024'
    replacement_sku = 1100
    calls = []
    resumed = False
    observed = datetime.now(timezone.utc)
    original_stamp = (observed - timedelta(seconds=30)).isoformat()
    resumed_stamp = observed.isoformat()
    async def api(self, path, **params):
        if path == '/api/v3/shops/by_square':
            return {'shops': [shop]}
        if path == '/api/v2/shops/990001':
            return {'shop': shop}
        assert path == '/api/v3/products/search'
        page = params['page']
        assert params == {
            'shop_number': shop['number'], 'community_id': shop['community_id'],
            'query': request.query, 'page': page, 'count': 24, 'products_without_shop': False,
        }
        assert 1 <= page <= 3
        calls.append(page)
        ids = list(range(1001 + 24 * (page - 1), min(1051, 1001 + 24 * page)))
        if resumed and page == 1:
            if boundary == 'reordered':
                ids[0], ids[1] = ids[1], ids[0]
            elif boundary == 'replaced':
                ids[-1] = replacement_sku
        rows = []
        for sku in ids:
            price = {'regular_price': 213 if resumed and page == 1 else 75}
            if sku == hidden_sku:
                price = {'type': 'one_price_yellow_to', 'price_to': 77, 'regular_price': 99}
            rows.append({'id': sku, 'name': f'Напиток Кола {sku} 1л', 'prices': price})
        return {'products_count': 50, 'promo_products': rows, 'shop_number': shop['number']}

    async def with_worker(self, operation, *, ready_timeout=55):
        return await operation()

    monkeypatch.setattr(Bristol, 'api', api)
    monkeypatch.setattr(Bristol, 'with_worker', with_worker)
    monkeypatch.setattr('grocery.bristol.now', lambda: resumed_stamp if resumed else original_stamp)

    initial = Engine(tmp_path)
    try:
        response = await initial.search(request)
        first, = initial._get_snapshot(response['search_id']).results
        assert calls == [1]
        assert len(first.offers) == 10
        assert all(offer.store.id == shop['number'] and offer.store_context_verified
                   and offer.stock is None and offer.availability == 'unknown' for offer in first.offers)
        assert str(hidden_sku) not in {offer.catalog_product_id for offer in first.catalog_price_evidence}
        offer_key = key(next(offer for offer in first.offers if offer.catalog_product_id == '1001'))
        saved, = initial.catalog_queue.rows()
        assert saved['status'] == 'pending'
        assert saved['state']['next_offset'] == 24
        assert saved['seen_ids'] == [str(sku) for sku in range(1001, 1025)]
        assert saved['unresolved_ids'] == [str(hidden_sku)]
        assert saved['full_assortment_verified'] is False
        with initial.price_history.connect() as db:
            assert db.execute('SELECT observed, price FROM prices WHERE identity = ?', (offer_key,)).fetchall() == [
                (original_stamp, 75),
            ]
    finally:
        await initial.transport.close()

    resumed = True
    calls.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_bristol(reopened, saved)

        updated = reopened.catalog_queue.get(saved['id'])
        assert updated['full_assortment_verified'] is False
        if boundary != 'unchanged':
            assert calls[0] == 1
            seen = set(updated['seen_ids'])
            if any(page > 1 for page in calls):
                if boundary == 'replaced':
                    assert old_last_sku not in seen and str(replacement_sku) in seen
                with reopened.price_history.connect() as db:
                    assert db.execute('SELECT observed, price FROM prices WHERE identity = ? ORDER BY observed',
                                      (offer_key,)).fetchall() == [(original_stamp, 75), (resumed_stamp, 213)]
            else:
                assert updated['status'] != 'complete'
                assert not seen.intersection(str(sku) for sku in range(1025, 1051))
                assert result.get('pages_read', result.get('continuation', {}).get('pages_read', 0)) <= 1
        else:
            assert calls == [1, 2, 3]
            assert result['continuation']['pages_read'] == 2
            assert updated['status'] == 'complete'
            assert updated['state']['next_offset'] is None
            assert updated['seen_ids'] == [str(sku) for sku in range(1001, 1051)]
            assert updated['unresolved_ids'] == [str(hidden_sku)]
            depth, = CatalogProgress(tmp_path).rows()
            assert depth['store']['id'] == shop['number']
            assert depth['scope'] == 'search_results'
            assert depth['complete'] and depth['unique_products_read'] == 50
            assert depth['full_assortment_verified'] is False
            with reopened.price_history.connect() as db:
                assert db.execute('SELECT observed, price FROM prices WHERE identity = ?', (offer_key,)).fetchall() == [
                    (original_stamp, 75),
                ]
                assert db.execute('SELECT COUNT(*) FROM prices WHERE observed = ?', (resumed_stamp,)).fetchone() == (26,)
    finally:
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_tail', [None, 'breadcrumb', 'subcategory', 'foreign_store', 'menu_changed',
                                     'head_variant_changed', 'page_502', 'postverify_502'],
                         ids=['natural-end', 'foreign-breadcrumb', 'foreign-subcategory', 'foreign-store',
                              'menu-restart', 'variant-restart', 'page-http-502', 'postverify-http-502'])
async def test_bristol_category_resumes_with_branch_prices_and_unknown_total(tmp_path, monkeypatch, bad_tail):
    scope = 'published_product_category'
    category = {'id': 135, 'name': 'Молочные продукты, сыр, яйца', 'slug': 'molochnye-produkty-syr-qjca-135'}
    shop = {
        'number': '10000000-0000-4000-8000-000000000001', 'id': 990001, 'community_id': 12,
        'name': 'Москва, Тестовая улица, 9', 'lat': 55.8, 'lon': 37.75, 'store_status': 'opened',
    }
    request = SearchRequest(
        query='категория 135', sources=['bristol'], per_source_limit=10,
        location={'source': 'test', 'address': shop['name'], 'latitude': shop['lat'],
                  'longitude': shop['lon'], 'radius_m': 100},
    )
    calls = []
    resumed = False
    observed = datetime.now(timezone.utc)
    original_stamp = (observed - timedelta(seconds=30)).isoformat()
    resumed_stamp = observed.isoformat()
    head = [str(sku) for sku in range(2001, 2025)]
    tail = ['2025', '2026']
    hidden = '2002'
    range_only = '2003'
    unpriced = {hidden, range_only}
    raw_error = 'private-fixture-sentinel'
    photo_link = ('https://api.mobile.bristol.ru/rails/active_storage/blobs/redirect/test--'
                  + 'a' * 40 + '/01234567-89ab-cdef-0123-456789abcdef.webp')

    def saved_cards():
        with closing(sqlite3.connect(CatalogProgress(tmp_path).path)) as db:
            row, = db.execute('SELECT data FROM passes').fetchone()
        return json.loads(row).get('sku_card_observations', {})

    async def api(self, path, **params):
        if path == '/api/v3/shops/by_square':
            return {'shops': [shop]}
        if path == '/api/v2/shops/990001':
            if resumed and bad_tail == 'postverify_502' and 2 in calls:
                raise CatalogHTTPError(502, raw_error)
            return {'shop': shop}
        if path == '/api/v2/regular/catalog/categories':
            assert params == {'consumer': 'website', 'shop_number': shop['number']}
            menu = [category]
            if resumed and bad_tail == 'menu_changed':
                menu.append({'id': 137, 'name': 'Кондитерские изделия', 'slug': 'konditerskie-137'})
            return {'regular_categories': menu}
        assert path == '/api/v3/products'
        page = params['page']
        assert params == {
            'shop_number': shop['number'], 'community_id': shop['community_id'], 'category_id': 135,
            'page': page, 'count': 24, 'products_without_shop': False,
        }
        assert page in (1, 2)
        calls.append(page)
        if resumed and bad_tail == 'page_502' and page == 2:
            raise CatalogHTTPError(502, raw_error)
        rows = []
        for sku in head if page == 1 else tail:
            prices = {'regular_price': 213 if resumed and page == 1 else 75}
            if sku == hidden:
                prices = {}
            elif sku == range_only:
                prices = {'type': 'one_price_yellow_to', 'price_to': 77, 'regular_price': 99}
            category_token = '999' if page == 2 and sku == tail[-1] and bad_tail == 'subcategory' else '178'
            amount = 400 if resumed and sku == hidden and bad_tail == 'head_variant_changed' else 200
            row = {'id': int(sku), 'name': f'Творог {sku} {amount} г', 'prices': prices,
                   'categories': [category_token]}
            if sku == hidden:
                row['remnants_amount'] = 0
                row['main_photo'] = photo_link
            if sku == range_only:
                row['remnants_amount'] = 5
            if sku == tail[0]:
                row['remnants_amount'] = True
            if sku == tail[-1]:
                row['name'] = f'Творог {sku} 200/400 г'
                row['remnants_amount'] = 6
                if bad_tail == 'foreign_store':
                    row['shop_number'] = 'other-store'
            rows.append(row)
        breadcrumb_id = 999 if page == 2 and bad_tail == 'breadcrumb' else 135
        return {
            'category_name': category['name'],
            'breadcrumbs': [{'url': '/', 'name': 'Главная'}, {'url': '/catalog', 'name': 'Каталог'},
                            {'url': f'/category/{breadcrumb_id}', 'name': category['name']}],
            'filters': [{'filter_by': 'subcategory_list', 'items': [{'id': 178, 'name': 'Молочные продукты'}]}],
            'promo_products': rows,
        }

    async def with_worker(self, operation, *, ready_timeout=55):
        return await operation()

    monkeypatch.setattr(Bristol, 'api', api)
    monkeypatch.setattr(Bristol, 'with_worker', with_worker)
    monkeypatch.setattr('grocery.bristol.now', lambda: resumed_stamp if resumed else original_stamp)

    initial = Engine(tmp_path)
    try:
        response = await initial.search(request)
        source, = initial._get_snapshot(response['search_id']).results
        assert calls == [1]
        assert {offer.catalog_product_id for offer in source.catalog_price_evidence} == set(head) - unpriced
        first_offer = next(offer for offer in source.catalog_price_evidence if offer.catalog_product_id == head[0])
        offer_key = key(first_offer)
        saved, = initial.catalog_queue.rows()
        state = saved['state']
        assert saved['status'] == 'pending' and saved['seen_ids'] == head
        assert set(saved['unresolved_ids']) == unpriced
        assert state['scope'] == scope and state['next_offset'] == 24 and state['total_index_hits'] is None
        assert state['bristol_category_id'] == category['id']
        assert state['bristol_category_title'] == category['name']
        assert state['bristol_category_slug'] == category['slug']
        assert state['bristol_category_head'] == head and state['bristol_category_head_verified'] is False
        assert state['bristol_food_menu']['retailer_menu_rows'] == 1
        original_menu = state['bristol_food_menu']['fingerprint']
        with initial.price_history.connect() as db:
            original_prices = db.execute('SELECT identity, observed, price FROM prices ORDER BY identity').fetchall()
        assert len(original_prices) == 22 and all(row[1:] == (original_stamp, 75) for row in original_prices)
        original_cards = saved_cards()
        assert set(original_cards) == set(head)
        assert original_cards[hidden] == {
            'name': f'Творог {hidden} 200 г', 'package_amount': 200, 'package_unit': 'g',
            'observed_at': original_stamp, 'published_availability': 'unknown',
            'published_stock_indicator_segments': 0, 'photo_candidate': photo_link,
        }
        assert original_cards[range_only]['published_stock_indicator_segments'] == 5
        assert 'bristol_category_cards' not in state
        checkpoint, = source.browser_evidence['pagination']
        initial.catalog_queue.record(request, checkpoint, catalog_result=source)
        assert initial.catalog_queue.get(saved['id']) == saved
        assert saved_cards() == original_cards
    finally:
        await initial.transport.close()

    resumed = True
    calls.clear()
    reopened = Engine(tmp_path)
    try:
        restart = bad_tail in {'menu_changed', 'head_variant_changed'}
        result = await continue_bristol(reopened, saved, max_pages=1 if restart else 2)
        updated = reopened.catalog_queue.get(saved['id'])
        depth, = CatalogProgress(tmp_path).rows()
        assert depth['store']['id'] == shop['number'] and depth['scope'] == scope
        if restart:
            assert result['status'] == 'index_restarted'
            assert calls == ([1] if bad_tail == 'head_variant_changed' else [])
            assert updated['state']['next_offset'] == 0 and not updated['seen_ids']
            assert depth['unique_products_read'] == 0 and not depth['end_reached']
            assert saved_cards() == {}

            calls.clear()
            result = await continue_bristol(reopened, updated, max_pages=1)
            updated = reopened.catalog_queue.get(saved['id'])
            depth, = CatalogProgress(tmp_path).rows()
            assert calls == [1] and result['continuation']['pages_read'] == 1
            assert (updated['state']['bristol_food_menu']['fingerprint'] != original_menu) == (bad_tail == 'menu_changed')
            assert updated['state']['next_offset'] == 24 and updated['seen_ids'] == head
            assert depth['unique_products_read'] == 24 and not depth['end_reached']
            assert depth['pages'] == 1
            assert saved_cards()[hidden]['observed_at'] == resumed_stamp
            assert saved_cards()[hidden]['package_amount'] == (400 if bad_tail == 'head_variant_changed' else 200)
            return
        assert depth['total'] is None and depth['complete'] is False and depth['full_assortment_verified'] is False
        published = depth['published_category']
        assert published['category_id'] == category['id']
        assert published['title'] == category['name'] and published['slug'] == category['slug']
        assert published['head_verified'] is (bad_tail is None)
        prices = depth['sku_price_observations']
        assert prices['with_saved_price_evidence'] == (22 if bad_tail else 24)
        fields = depth['catalog_field_coverage']
        total = 24 if bad_tail else 26
        assert fields['exact_name'] == {'confirmed': 24 if bad_tail else 25, 'total': total}
        assert fields['published_name'] == {'confirmed': total, 'total': total}
        assert fields['published_stock_indicator'] == {'confirmed': 2, 'total': total}
        assert fields['published_photo_links'] == {'confirmed': 1, 'total': total}
        assert fields['working_photo'] == {'confirmed': 0, 'total': total}
        assert fields['availability'] == {'confirmed': 0, 'total': total}
        assert depth['physical_shelf_verified'] is False
        group, = CatalogProgress(tmp_path).bristol_menu_progress(shop['number'])['categories']
        assert group['catalog_field_coverage'] == fields

        if bad_tail:
            assert calls == ([1, 2, 1] if bad_tail == 'postverify_502' else [1, 2])
            assert result['pages_read'] == 0
            assert updated['state']['next_offset'] == 24 and updated['seen_ids'] == head
            assert depth['unique_products_read'] == 24 and depth['end_reached'] is False
            assert saved_cards() == original_cards
            if bad_tail in {'page_502', 'postverify_502'}:
                cause = {'code': 'catalog_read_failed', 'http_status': 502}
                if bad_tail == 'page_502':
                    cause.update(stage='page', page=2)
                else:
                    cause['stage'] = 'store_verify_after'
                assert result['status'] == updated['last_error'] == 'catalog_read_failed'
                assert result['read_failure'] == updated['state']['read_failure'] == cause
                assert raw_error not in str(result) and raw_error not in str(updated['state'])
            elif bad_tail == 'foreign_store':
                assert result['status'] == 'store_context_unverified'
            else:
                assert result['status'] == 'category_context_unverified'
                assert 'http_status' not in result.get('read_failure', {})
        else:
            assert calls == [1, 2, 1]
            assert result['continuation']['pages_read'] == 1
            assert updated['status'] == 'complete' and updated['state']['next_offset'] is None
            assert updated['seen_ids'] == head + tail and set(updated['unresolved_ids']) == unpriced
            assert updated['state']['bristol_category_head_verified'] is True
            assert depth['unique_products_read'] == 26 and depth['end_reached'] is True
            cards = saved_cards()
            assert len(cards) == 26 and all(cards[sku] == card for sku, card in original_cards.items())
            for sku in tail:
                assert cards[sku]['observed_at'] == resumed_stamp
                assert 'published_stock_indicator_segments' not in cards[sku]
            assert 'package_amount' not in cards[tail[-1]]
            source, = reopened._get_snapshot(result['search_id']).results
            suffix = [offer for offer in source.offers if offer.catalog_product_id in tail]
            assert {offer.catalog_product_id for offer in suffix} == set(tail)
            for offer in suffix:
                assert offer.price_rub == 75 and offer.observed_at == resumed_stamp
                assert offer.store.id == shop['number'] and offer.store_context_verified
                assert offer.stock is None and offer.availability == 'unknown'

        with reopened.price_history.connect() as db:
            if bad_tail:
                assert db.execute('SELECT identity, observed, price FROM prices ORDER BY identity').fetchall() == original_prices
            assert db.execute('SELECT observed, price FROM prices WHERE identity = ?', (offer_key,)).fetchall() == [
                (original_stamp, 75),
            ]
            assert db.execute('SELECT COUNT(*) FROM prices WHERE observed = ?', (resumed_stamp,)).fetchone() == (
                0 if bad_tail else 2,
            )
    finally:
        await reopened.transport.close()
