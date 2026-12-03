import json
from types import SimpleNamespace

import pytest

from grocery.background_ozon import BackgroundOzon, fresh_page, selected_address
from grocery.catalog_queue import CatalogQueue
from grocery.models import Location, SearchRequest
from grocery.ozon_fresh import parse_product, parse_tiles
from grocery.ranking import access_group


FIRST_ADDRESS = 'Тестовая ул., 11 к. 3'
OTHER_ADDRESS = 'Тестовая ул., 11 к. 1'
LOCATION = Location(address='Москва, Тестовая улица, дом 11 корпус 3')


def catalog(address=FIRST_ADDRESS, sku=None, fresh=True):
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
    assert selected_address(data, LOCATION.address)
    assert not selected_address(catalog(OTHER_ADDRESS), LOCATION.address)
    assert not selected_address(catalog('Москва'), LOCATION.address)
    assert not selected_address(catalog('Москва'), 'Москва')
    assert not selected_address(catalog('Тестовая ул.'), 'Тестовая ул.')


def test_a_matching_old_address_cannot_hide_a_second_building_in_the_address_widget():
    data = catalog(FIRST_ADDRESS)
    state = json.loads(data['widgetStates']['addressBookBarWeb-1'])
    state['customCell']['cells'].append({'type':'text','text':{'text':OTHER_ADDRESS}})
    data['widgetStates']['addressBookBarWeb-1'] = json.dumps(state)
    assert selected_address(data, LOCATION.address) is None


def test_conflicting_card_price_breakdowns_are_not_payable_evidence():
    data = catalog(FIRST_ADDRESS, '688374530')
    data['widgetStates']['webPrice-2'] = data['widgetStates']['webPrice-1']
    assert parse_product(data, '688374530')['price'] == 79
    data['widgetStates']['webPrice-2'] = json.dumps({'price':'89 ₽','isAvailable':True})
    assert parse_product(data, '688374530') is None


@pytest.mark.parametrize('origin,valid', [('', True), ('https://www.ozon.ru', True),
    ('http://www.ozon.ru', False), ('https://another.example', False)])
def test_fresh_composer_url_must_belong_to_ozon(origin, valid):
    data = catalog()
    data['pageInfo']['url'] = origin + data['pageInfo']['url']
    assert fresh_page(data, query='кола') is valid


@pytest.mark.asyncio
async def test_brand_subcategory_keeps_fresh_home_and_sku_guards():
    provider=BackgroundOzon(SimpleNamespace())
    async def page(path):
        if path.startswith('/product/'):
            data=catalog(FIRST_ADDRESS, '688374530', True)
            data['widgetStates']['webProductHeading-1']=json.dumps({'title':'Напиток Evervess Cola 1 л'})
            return data
        data=catalog()
        data['pageInfo']['url']='/category/gazirovka-energetiki-94671000/evervess-142401328/?miniapp=supermarket&text=Evervess'
        return data
    provider.page=page
    result=await provider.read_catalog(SearchRequest(query='Evervess', location=LOCATION))
    assert len(result.offers)==1 and result.offers[0].catalog_context_verified
    data=await page('/category/')
    assert not fresh_page(data,query='Pepsi')
    data['pageInfo']['url']=data['pageInfo']['url'].replace('miniapp=supermarket','miniapp=market')
    assert not fresh_page(data,query='Evervess')


@pytest.mark.asyncio
@pytest.mark.parametrize('address,fresh,count', [(FIRST_ADDRESS, True, 1),
    (OTHER_ADDRESS, True, 0), (FIRST_ADDRESS, False, 0)])
async def test_product_rechecks_home_fresh_and_ordinary_price(address, fresh, count):
    provider = BackgroundOzon(SimpleNamespace())
    async def page(path):
        return catalog(address, '688374530', fresh) if path.startswith('/product/') else catalog()
    provider.page = page
    req = SearchRequest(query='кола', location=LOCATION)
    result = await provider.read_catalog(req)
    assert len(result.offers) == count
    if count:
        offer = result.offers[0]
        assert offer.catalog_product_id == '688374530'
        assert offer.price_rub == 79 and not offer.requires_loyalty
        assert access_group(offer, req) == 'address_catalog'
        assert offer.stock is None and not offer.delivery_address_verified


@pytest.mark.asyncio
async def test_two_addresses_keep_prices_and_pagination_separate():
    first, second = 'Тестовая ул., 11 к. 1', 'Тестовая ул., 11 к. 2'
    provider = BackgroundOzon(SimpleNamespace())
    catalog_address = first
    card_address = first

    async def page(path):
        if not path.startswith('/product/'):
            return catalog(catalog_address)
        data = catalog(card_address, '688374530')
        price = 79 if card_address == first else 89
        data['widgetStates']['webPrice-1'] = json.dumps({'price': f'{price} ₽', 'isAvailable': True})
        return data

    provider.page = page
    request_a = SearchRequest(query='кола', location=Location(address=first))
    request_b = SearchRequest(query='кола', location=Location(address=second))
    result_a = await provider.read_catalog(request_a)
    assert result_a.offers[0].price_rub == 79
    assert result_a.browser_evidence['pagination'][0]['selected_address'] == first
    wrong_search = await provider.read_catalog(request_b)
    assert wrong_search.error_code == 'address_context' and not wrong_search.offers
    assert 'pagination' not in wrong_search.browser_evidence
    catalog_address = second
    wrong_card = await provider.read_catalog(request_b)
    assert not wrong_card.offers and wrong_card.browser_evidence['detail_failures'] == 1
    card_address = second
    result_b = await provider.read_catalog(request_b)
    assert result_b.offers[0].price_rub == 89
    assert result_b.browser_evidence['pagination'][0]['selected_address'] == second
    assert result_b.browser_evidence['warehouse_context'] == 'unknown'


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
    result = await provider.read_catalog(SearchRequest(query='кола', location=LOCATION))
    assert result.error_code == 'page_changed'
    assert result.browser_evidence['pagination_restart_address']
    assert len(paths) == 1 and '&page=' not in paths[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('link', [
    None,
    '/category/supermarket-25000/?miniapp=supermarket&text=кола&page=3',
    '/category/supermarket-25000/?miniapp=supermarket&text=чай&page=2',
    '/category/other-9000/?miniapp=supermarket&text=кола&page=2',
    'https://other.invalid/category/supermarket-25000/?miniapp=supermarket&text=кола&page=2',
])
async def test_unverified_paginator_never_closes_query_cursor(tmp_path, link):
    provider = BackgroundOzon(SimpleNamespace())
    req = SearchRequest(query='кола', location=LOCATION)
    listing = catalog()
    if link is not None:
        listing['widgetStates']['infiniteVirtualPaginator-1'] = json.dumps({'nextPage':link})
    calls = []

    async def page(path):
        calls.append(path)
        return catalog(FIRST_ADDRESS, '688374530') if path.startswith('/product/') else listing

    provider.page = page
    result = await provider.read_catalog(req)
    cursor, = result.browser_evidence['pagination']
    assert result.error_code == 'pagination_unverified' and len(result.offers) == 1
    assert cursor['processed_product_ids'] == ['688374530']
    assert cursor['next_page'] == 1 and cursor['next_detail_offset'] == 1
    row = CatalogQueue(tmp_path).record(req, cursor)
    assert row['status'] == 'paused' and not row['full_assortment_verified']
    assert row['last_error'] == 'pagination_unverified'
    assert len(calls) == 2

    # If Fresh later explicitly reports the end, recheck the listing without rereading its known SKU.
    provider.continuation_state = cursor
    listing['widgetStates']['infiniteVirtualPaginator-1'] = json.dumps({'nextPage':''})
    confirmed = await provider.read_catalog(req)
    tail, = confirmed.browser_evidence['pagination']
    assert tail['next_page'] is None and tail['query_pagination_boundary'] == 'end_reported'
    assert tail['processed_product_ids'] == [] and len(calls) == 3


@pytest.mark.asyncio
async def test_address_change_during_detail_batch_preserves_only_the_accepted_prefix():
    provider = BackgroundOzon(SimpleNamespace())
    listing = catalog()
    tile = json.loads(listing['widgetStates']['tileGridDesktop-1'])['items'][0]
    ids = ['688374530','688374531','688374532']
    listing['widgetStates']['tileGridDesktop-1'] = json.dumps({'items':[tile | {'sku':sku} for sku in ids]})
    listing['widgetStates']['infiniteVirtualPaginator-1'] = json.dumps({'nextPage':''})
    calls = []
    addresses = {ids[1]:OTHER_ADDRESS}

    async def page(path):
        calls.append(path)
        if not path.startswith('/product/'):
            return listing
        sku = path.split('/')[2]
        return catalog(addresses.get(sku, FIRST_ADDRESS), sku)

    provider.page = page
    req = SearchRequest(query='кола', location=LOCATION)
    first = await provider.read_catalog(req)
    cursor, = first.browser_evidence['pagination']
    assert first.error_code == 'address_context'
    assert [offer.id for offer in first.offers] == ids[:1]
    assert cursor['processed_product_ids'] == ids[:1] and cursor['next_detail_offset'] == 1
    assert cursor['unresolved_product_ids'] == []
    assert [path.split('/')[2] for path in calls if path.startswith('/product/')] == ids[:2]

    addresses.clear()
    provider.continuation_state = cursor
    calls.clear()
    continued = await provider.read_catalog(req)
    assert [offer.id for offer in continued.offers] == ids[1:]
    assert continued.browser_evidence['pagination'][0]['next_page'] is None
    assert [path.split('/')[2] for path in calls if path.startswith('/product/')] == ids[1:]
