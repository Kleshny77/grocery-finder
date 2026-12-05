from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI

from grocery.live_product import read_nearby, install, product_content, x5_product_content
from grocery.models import SearchRequest
from test_providers import MagnitTransport


class ExactTransport(MagnitTransport):
    async def read_detail(self, url, **kwargs):
        data = await super().read_detail(url, **kwargs)
        data.update(name='Шампунь 1л', promotion={'oldPrice': 20000})
        store = data['storeCode']
        if store == '2': data.update(isMissing=True, price=0, quantity=0)
        if store == '3': data['storeCode'] = 'wrong'
        if store == '4': raise httpx.ReadTimeout('private upstream details')
        if store == '5': data.update(price=0, quantity=None)
        return data


@pytest.mark.asyncio
async def test_exact_product_compares_branches_without_search_or_false_missing():
    transport = ExactTransport(local_stores=5)
    result = await read_nearby(transport, SearchRequest(query='1000443923'))
    assert transport.search_requests == []
    assert len(transport.detail_requests) == 5
    assert all('/goods/1000443923/stores/' in url for url, _ in transport.detail_requests)
    assert result['coverage']['map_found'] == 5
    assert result['coverage']['priced'] == 1
    assert result['coverage']['unavailable'] == 1
    assert result['coverage']['unknown'] == 3
    statuses = {r['store']['id']: r['status'] for r in result['branches']}
    assert statuses == {'1': 'priced', '2': 'unavailable', '3': 'context_mismatch', '4': 'request_failed', '5': 'price_missing'}
    offer = result['branches'][0]['offer']
    assert offer['price_rub'] == 120 and offer['regular_price_rub'] == 200
    assert offer['unit_price'] == 120 and offer['unit_price_unit'] == 'liter'
    assert 'private upstream' not in str(result)


@pytest.mark.asyncio
async def test_reopening_reads_again_and_does_not_reuse_old_price():
    transport = ExactTransport()
    first = await read_nearby(transport, SearchRequest(query='11'))
    transport.detail_overrides['price'] = 7000
    second = await read_nearby(transport, SearchRequest(query='11'))
    assert len(transport.detail_requests) == 2
    assert first['branches'][0]['offer']['price_rub'] == 120
    assert second['branches'][0]['offer']['price_rub'] == 70
    assert first['branches'][0]['observed_at'] < second['branches'][0]['observed_at']


@pytest.mark.asyncio
async def test_magnit_various_brands_does_not_treat_one_label_as_branch_nutrition():
    transport = ExactTransport()
    transport.detail_overrides.update(details=[
        {'type':'tableType','name':'Характеристики','parameters':[{'name':'Бренд','value':'Различные бренды'}]},
        {'type':'nutritionFactsType','name':'Пищевая ценность на 100 г',
         'parameters':[{'name':'Белки','value':'12 г'}]},
    ])
    result = await read_nearby(transport, SearchRequest(query='11'))
    branch, = result['branches']
    assert branch['status'] == 'priced' and branch['offer']['price_rub'] == 120
    assert branch['offer']['metrics']['manufacturer_varies'] is True
    assert branch['offer']['nutrition']['protein'] is None


@pytest.mark.asyncio
async def test_magnit_inconsistent_label_is_hidden_from_product_and_address_price(tmp_path):
    from grocery.catalog_labels import apply_magnit_package_fields
    from grocery.models import Offer

    details = [{'type':'nutritionFactsType','name':'Пищевая ценность в 100 граммах',
                'parameters':[{'name':'Ккал','value':'4'}, {'name':'Белки','value':'3'},
                              {'name':'Жиры','value':'3.2'}]}]
    media = product_content({'id':'11','name':'Кефир 930 г','details':details},'11')
    assert media['nutrition_conflicting'] and media['nutrition']['kcal'] is None

    transport = ExactTransport()
    transport.detail_overrides['details'] = details
    result = await read_nearby(transport, SearchRequest(query='11'))
    branch, = result['branches']
    assert branch['status'] == 'priced' and branch['offer']['price_rub'] == 120
    assert branch['offer']['nutrition']['kcal'] is None
    assert any('калорийность и БЖУ' in line for line in branch['offer']['warnings'])

    saved = Offer.model_validate(branch['offer'] | {
        'nutrition':{'basis':'100g','kcal':4,'protein':3,'fat':3.2}})
    restored, = apply_magnit_package_fields(tmp_path,[saved])
    assert restored.nutrition.kcal is None and restored.price_rub == saved.price_rub
    assert saved.nutrition.kcal == 4


@pytest.mark.asyncio
async def test_public_route_uses_bounded_background_job_and_no_cache():
    transport = ExactTransport()
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=transport))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            page = await client.get('/products/magnit/11')
            assert page.status_code == 200 and page.headers['cache-control'] == 'no-store'
            assert (await client.get('/products/magnit/not-an-id')).status_code == 400
            assert (await client.post('/api/products/magnit/11/start?radius_m=99999')).status_code == 422
            assert (await client.post('/api/products/magnit/11/start?zone=unknown')).status_code == 422
            start = (await client.post('/api/products/magnit/11/start')).json()
            assert start['status'] == 'running'
            result = (await client.get('/api/product-jobs/' + start['job_id'])).json()
            assert result['status'] == 'complete' and result['coverage']['priced'] == 1
            assert result['request_budget']['limit'] == 90
    finally:
        await jobs.close()


def test_visual_card_keeps_photos_when_branch_has_no_stock_and_filters_urls():
    result = product_content({'id': '11', 'name': 'Шампунь', 'isMissing': True, 'price': 0,
        'gallery': [{'type': 'IMAGE', 'url': 'https://images-foodtech.magnit.ru/photo.webp'},
                    {'type': 'IMAGE', 'url': 'https://other.example/photo.webp'},
                    {'type': 'VIDEO', 'url': 'https://images-foodtech.magnit.ru/video'}],
        'details': [{'type': 'stringType', 'name': 'Описание', 'value': 'Описание товара'},
                    {'type': 'tableType', 'name': 'Характеристики', 'parameters': [
                        {'name': 'Бренд', 'value': 'Concept'}]}]}, '11')
    assert result['images'] == ['https://images-foodtech.magnit.ru/photo.webp']
    assert result['sections'][1]['rows'][0]['value'] == 'Concept'
    assert 'price' not in result
    with pytest.raises(ValueError):
        product_content({'id': 'different', 'name': 'Другой товар'}, '11')


@pytest.mark.asyncio
async def test_opening_visual_card_reads_only_one_product_not_all_branches():
    transport = ExactTransport(local_stores=5)
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=transport))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            response = await client.get('/api/products/magnit/11/detail?store=2')
            assert response.status_code == 200 and response.json()['name'] == 'Шампунь 1л'
            assert response.headers['cache-control'] == 'no-store'
            assert len(transport.detail_requests) == 1
            assert '/stores/2' in transport.detail_requests[0][0]
            assert transport.search_requests == []
            assert (await client.get('/api/products/magnit/11/detail?store=invalid')).status_code == 422
    finally:
        await jobs.close()


def test_x5_visual_content_keeps_product_photos_and_never_returns_price():
    data = {'plu': 4418091, 'name': 'Шоколад Elit', 'package_quantity': '30 г',
        'image_links': {'normal': ['https://catalog-images.x5static.net/product/main/800.jpeg',
                                  'http://localhost/private']}, 'is_available': False,
        'prices': {'regular': 49.99}, 'ingredients': 'Состав',
        'attributes': [{'name': 'Вес', 'value': '0.03', 'uom': 'кг'},
                       {'name': 'Белки', 'value': '8.1', 'uom': 'г'}]}
    result = x5_product_content(data, '4418091')
    assert result['images'] == ['https://catalog-images.x5static.net/product/main/800.jpeg']
    assert result['sections'][0] == {'title': 'Состав', 'text': 'Состав'}
    assert result['sections'][1]['rows'] == [{'name': 'Вес', 'value': '0.03 кг'}]
    assert 'price' not in result and 'prices' not in result
    with pytest.raises(ValueError):
        x5_product_content(data, 'other')


@pytest.mark.asyncio
async def test_x5_card_route_uses_background_reader_and_validates_store(monkeypatch):
    calls = []
    async def read(transport, product_id, store):
        calls.append((product_id, store))
        return {'id': product_id, 'name': 'Шоколад', 'images': [], 'sections': []}
    monkeypatch.setattr('grocery.live_product.read_x5_product', read)
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=None))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            assert (await client.get('/products/pyaterochka/4418091')).status_code == 200
            response = await client.get('/api/products/pyaterochka/4418091/detail?store=37PB')
            assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
            assert calls == [('4418091', '37PB')]
            assert (await client.get('/api/products/pyaterochka/4418091/detail?store=wrong')).status_code == 422
            assert (await client.get('/api/products/pyaterochka/invalid/detail')).status_code == 400
    finally:
        await jobs.close()
