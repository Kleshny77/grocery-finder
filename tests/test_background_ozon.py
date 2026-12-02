import json
from types import SimpleNamespace

import pytest

from grocery.background_ozon import BackgroundOzon, selected_address
from grocery.models import SearchRequest
from grocery.ozon_fresh import parse_tiles
from grocery.ranking import access_group


def catalog(address='Амурская ул., 1а к. 3', sku=None, fresh=True):
    states = {'addressBookBarWeb-1': {'customCell': {'cells': [
        {'type': 'text', 'text': {'text': address}}]}}}
    path = '/category/supermarket-25000/?miniapp=supermarket&text=кола'
    if sku:
        path = f'/product/{sku}/?miniapp=supermarket'
        states.update({'webDetailSKU-1': {'isFresh': fresh, 'text': 'Артикул: ' + sku},
            'webProductHeading-1': {'title': 'Напиток Cola 1 л'},
            'webPrice-1': {'price': '79 ₽', 'cardPrice': '77 ₽', 'isAvailable': True}})
    else:
        states['tileGridDesktop-1'] = {'items': [{'sku': 688374530, 'mainState': [
            {'id': 'name', 'type': 'textDS', 'textDS': {'text': 'Напиток Cola 1 л'}}]}]}
    return {'pageInfo': {'url': path}, 'widgetStates': {k: json.dumps(v) for k, v in states.items()}}


def test_native_textds_tile_and_actual_address_cell():
    data = catalog()
    assert parse_tiles(data)[0]['name'] == 'Напиток Cola 1 л'
    assert selected_address(data, SearchRequest(query='кола').location.address)
    assert not selected_address(catalog('Амурская ул., 1а к. 1'), SearchRequest(query='кола').location.address)
    assert not selected_address(catalog('Москва'), SearchRequest(query='кола').location.address)


@pytest.mark.asyncio
async def test_brand_subcategory_keeps_fresh_home_and_sku_guards():
    provider=BackgroundOzon(SimpleNamespace())
    async def page(path):
        if path.startswith('/product/'):
            data=catalog('Амурская ул., 1а к. 3', '688374530', True)
            data['widgetStates']['webProductHeading-1']=json.dumps({'title':'Напиток Evervess Cola 1 л'})
            return data
        data=catalog()
        data['pageInfo']['url']='/category/gazirovka-energetiki-94671000/evervess-142401328/?miniapp=supermarket&text=Evervess'
        return data
    provider.page=page
    result=await provider.read_catalog(SearchRequest(query='Evervess'))
    assert len(result.offers)==1 and result.offers[0].catalog_context_verified
    from grocery.background_ozon import fresh_page
    data=await page('/category/')
    assert not fresh_page(data,query='Pepsi')
    data['pageInfo']['url']=data['pageInfo']['url'].replace('miniapp=supermarket','miniapp=market')
    assert not fresh_page(data,query='Evervess')


@pytest.mark.asyncio
@pytest.mark.parametrize('address,fresh,count', [('Амурская ул., 1а к. 3', True, 1),
    ('Амурская ул., 1а к. 1', True, 0), ('Амурская ул., 1а к. 3', False, 0)])
async def test_product_rechecks_home_fresh_and_ordinary_price(address, fresh, count):
    provider = BackgroundOzon(SimpleNamespace())
    async def page(path):
        return catalog(address, '688374530', fresh) if path.startswith('/product/') else catalog()
    provider.page = page
    req = SearchRequest(query='кола')
    result = await provider.read_catalog(req)
    assert len(result.offers) == count
    if count:
        offer = result.offers[0]
        assert offer.price_rub == 79 and not offer.requires_loyalty
        assert access_group(offer, req) == 'address_catalog'
        assert offer.stock is None and not offer.delivery_address_verified


@pytest.mark.asyncio
async def test_resumed_full_page_checks_previous_page_before_reading_prices():
    provider = BackgroundOzon(SimpleNamespace())
    provider.verify_boundary = True
    provider.continuation_state = {'page':1, 'next_page':2, 'product_ids':['removed-sku']}
    paths = []
    async def page(path):
        paths.append(path)
        return catalog()
    provider.page = page
    result = await provider.read_catalog(SearchRequest(query='кола'))
    assert result.error_code == 'page_changed'
    assert result.browser_evidence['pagination_restart_address']
    assert len(paths) == 1 and '&page=' not in paths[0]
