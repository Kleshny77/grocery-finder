import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from grocery.bristol import Bristol
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key
from grocery.shopping_api import install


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
    app = FastAPI()
    jobs = SearchJobs(reopened.search)
    install(app, reopened, jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            async def continue_from_queue():
                body = {'queue_id': saved['id'], 'expected_last_attempt': saved['last_attempt'],
                        'max_pages': 2, 'max_requests': 12, 'budget_seconds': 25}
                state = (await client.post('/api/catalog-queue/continue', json=body)).raise_for_status().json()
                job_id = state['job_id']
                while state.get('status') == 'running':
                    state = (await client.get(f'/api/catalog-queue/jobs/{job_id}')).raise_for_status().json()
                return state

            result = await asyncio.wait_for(continue_from_queue(), timeout=10)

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
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await reopened.transport.close()
