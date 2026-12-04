"""Keep an exact native X5 label ahead of cached public-card content."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from grocery import list_workflow, selected_refresh
from grocery.catalog_labels import supports_product_fields, verified_label_origin
from grocery.engine import Engine
from grocery.models import Nutrition, Offer, SearchRequest, Store


@pytest.mark.asyncio
async def test_x5_exact_native_label_survives_cached_media_in_normal_list_api(tmp_path):
    data = json.loads((Path(__file__).parent / 'fixtures/x5_selected_detail.json').read_text())
    previous = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    old = Offer(id='3634908', source='pyaterochka',
        name='Творог Лебедяньмолоко 9% БЗМЖ 300г', amount=300, amount_unit='g',
        price_rub=149.99, fulfillment='pickup', store_context_verified=True,
        store=Store(id='37PB', name='Пятёрочка', address='Москва, Тестовая улица, 1',
                    latitude=55.8, longitude=37.7), observed_at=previous)

    class Reader:
        catalog_base = 'https://5d.5ka.ru/api'

        async def store_payload(self, request):
            return {}

        def parse_stores(self, payload, request):
            return [old.store], []

        async def get(self, url, **params):
            return deepcopy(data)

    request = SearchRequest(query='творог', sources=['pyaterochka'])
    current = await selected_refresh.read_x5(Reader(), old, request)
    assert selected_refresh.context_equal(old, current) and selected_refresh.same_variant(old, current)
    assert current.nutrition.basis == '100g' and current.nutrition.kcal == 157
    native = current.model_dump()
    engine = Engine(tmp_path)
    try:
        saved = {'id':'native', 'name':'Native X5', 'request':request.model_dump(),
                 'items':[{'id':'one', 'offer':native, 'quantity':1,
                           'selected':False, 'purchased':True}]}
        engine.shopping.write('lists', 'native', saved)
        before = engine.shopping.read('lists', 'native')
        media = list_workflow.Media(engine)
        cache = media.root / (media.key(current) + '.json')
        cache.write_text(json.dumps({'id':current.id, 'name':current.name, 'images':[],
            'observed_at':previous,
            'nutrition':Nutrition(basis='100g', kcal=999, protein=1).model_dump()}))
        cached_bytes = cache.read_bytes()
        assert media.cached(current)['nutrition']['kcal'] == 999
        app = FastAPI()
        list_workflow.install(app, engine)
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            response = await client.get('/api/lists/native')
        assert response.status_code == 200
        row, = response.json()['items']
        summary = row['nutrition_summary']
        assert summary['label']['kcal'] == 157
        assert summary['label']['protein'] == 16
        assert summary['package_kcal'] == 471
        assert summary['observation'] == {
            'scope':'x5_store_product_detail', 'observed_at':current.observed_at,
            'source_url':'https://5d.5ka.ru/api/catalog/v2/stores/37PB/products/3634908',
            'cache_hit':False}
        assert row['offer'] == native
        assert row['selected'] is False and row['purchased'] is True
        assert engine.shopping.read('lists', 'native') == before
        assert cache.read_bytes() == cached_bytes
        assert old.observed_at == previous and old.nutrition.basis == 'unknown'
        assert supports_product_fields('pyaterochka', 'direct')
        assert not supports_product_fields('pyaterochka', 'yandex_eda')

        # A marker must remain tied to this exact branch, package and renderer.
        assert verified_label_origin(current) is not None
        for update in ({'name':'Творог Другой 300г'}, {'amount':200},
                       {'catalog_product_id':'3634909'}, {'store_context_verified':False},
                       {'sales_channel':'edadeal'}, {'nutrition':Nutrition(basis='unknown', kcal=157)},
                       {'store':current.store.model_copy(update={'id':'33BA'})}):
            assert verified_label_origin(current.model_copy(deep=True, update=update)) is None
        invalid = current.model_copy(deep=True)
        invalid.metrics['nutrition_observation']['basis_source_url'] = 'https://example.com/product.js'
        assert verified_label_origin(invalid) is None

        # Reading the label cannot make an undisclosed current price fresh.
        prices = data.pop('prices')
        data['is_available'] = False
        unavailable = await selected_refresh.read_x5(Reader(), old, request)
        assert unavailable.price_rub == old.price_rub and unavailable.price_is_reference_only
        assert unavailable.observed_at == previous
        assert verified_label_origin(unavailable)['observed_at'] != previous
        assert unavailable.nutrition.kcal == 157
        data['prices'] = prices
        data['is_available'] = True

        # Existing SKU/branch/variant rejection and unknown-label behavior remain.
        data['package_quantity'] = '200 г'
        changed = await selected_refresh.read_x5(Reader(), old, request)
        assert not selected_refresh.same_variant(old, changed)
        assert 'nutrition_observation' not in changed.metrics
        data['package_quantity'] = '300 г'
        data.pop('_published_label_basis')
        unknown = await selected_refresh.read_x5(Reader(), old, request)
        assert verified_label_origin(unknown) is None
        data['storeId'] = '33BA'
        assert await selected_refresh.read_x5(Reader(), old, request) is None
        data.pop('storeId')
        data['plu'] = 3634909
        assert await selected_refresh.read_x5(Reader(), old, request) is None
    finally:
        await engine.transport.close()
