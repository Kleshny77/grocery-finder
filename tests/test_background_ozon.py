import json
import os
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace

import pytest

from grocery.background_ozon import BackgroundOzon, fresh_page, selected_address
from grocery.background_worker import CatalogAccessBlocked, CatalogFormatError, CatalogHTTPError
from grocery.catalog_queue import CatalogQueue
from grocery.models import Location, SearchRequest
from grocery.ozon_fresh import parse_product, parse_tiles
from grocery.product_media import saved_photo
from grocery.ranking import access_group
from grocery.transport import NetworkBlocked


FIRST_ADDRESS = 'Тестовая ул., 11 к. 3'
OTHER_ADDRESS = 'Тестовая ул., 11 к. 1'
LOCATION = Location(address='Москва, Тестовая улица, дом 11 корпус 3')


@pytest.mark.parametrize('configured_runtime', [False, True])
def test_ozon_worker_checks_only_the_selected_runtime(tmp_path, monkeypatch, capsys, configured_runtime):
    script = Path(__file__).resolve().parents[1] / 'background-ozon-worker.py'
    runtime = tmp_path / 'service-runtime' if configured_runtime else script.parent / '.runtime'
    arguments = [str(script), 'browser']
    if configured_runtime:
        arguments.append(str(runtime))
    checked_paths = []
    is_file = Path.is_file

    def check_options(path):
        if path.name != 'background-ozon-options.json':
            return is_file(path)
        checked_paths.append(path)
        return False

    def unexpected_browser(**kwargs):
        pytest.fail('A missing options file must not start a browser')

    monkeypatch.setattr(sys, 'argv', arguments)
    monkeypatch.setattr(os, 'umask', lambda _mode: 0)
    monkeypatch.setattr(Path, 'is_file', check_options)
    monkeypatch.setitem(sys.modules, 'camoufox.async_api', SimpleNamespace(AsyncCamoufox=unexpected_browser))
    runpy.run_path(str(script), run_name='__main__')

    assert checked_paths == [runtime / 'background-ozon-options.json']
    assert json.loads(capsys.readouterr().out) == {'ready': False, 'error': 'needs_setup'}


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
    cover = 'https://ir.ozone.ru/s3/cola.webp'

    async def page(path):
        if not path.startswith('/product/'):
            return catalog()
        data = catalog(address, '688374530', fresh)
        data['widgetStates']['webGallery-1'] = json.dumps({'sku':'688374530','coverImage':cover})
        return data

    provider.page = page
    req = SearchRequest(query='кола', location=LOCATION)
    result = await provider.read_catalog(req)
    assert len(result.offers) == count
    assert set(result.browser_evidence['ozon_card_fields']) == ({'688374530'} if count else set())
    if count:
        offer = result.offers[0]
        assert offer.catalog_product_id == '688374530'
        assert offer.price_rub == 79 and not offer.requires_loyalty
        assert access_group(offer, req) == 'address_catalog'
        assert offer.stock is None and not offer.delivery_address_verified
        photo = saved_photo(offer)
        assert photo['sku'] == offer.catalog_product_id and photo['images'] == [cover]
        assert photo['observed_at'] == offer.observed_at and 'verification' not in photo


@pytest.mark.asyncio
@pytest.mark.parametrize('price_state', ['missing', 'conflicting'])
async def test_exact_card_fields_survive_absent_or_conflicting_prices(price_state):
    provider = BackgroundOzon(SimpleNamespace())
    sku = '688374530'
    cover = 'https://ir.ozone.ru/s3/cola.webp'

    async def page(path):
        if not path.startswith('/product/'):
            data = catalog()
            data['widgetStates']['infiniteVirtualPaginator-1'] = json.dumps({'nextPage': ''})
            return data
        data = catalog(FIRST_ADDRESS, sku)
        widgets = data['widgetStates']
        if price_state == 'missing':
            del widgets['webPrice-1']
        else:
            widgets['webPrice-2'] = json.dumps({'price': '89 ₽'})
        widgets['webGallery-1'] = json.dumps({'sku':sku, 'coverImage':cover,
                                              'images':[{'src':'https://example.test/foreign.png'}]})
        widgets['webNutritionInfo-1'] = json.dumps({'valuesSubtitle':'На 100 мл', 'values':[
            {'label':'ккал','value':'42'}, {'label':'белки','value':'0'},
            {'label':'жиры','value':'0'}, {'label':'углеводы','value':'10'},
        ]})
        return data

    provider.page = page
    result = await provider.read_catalog(SearchRequest(query='кола', location=LOCATION))

    assert not result.offers and not result.catalog_price_evidence
    evidence = result.browser_evidence['ozon_card_fields'][sku]
    assert set(evidence) == {'sku','name','url','observed_at','selected_address','nutrition','photo_candidates'}
    assert evidence['sku'] == sku and evidence['name'] == 'Напиток Cola 1 л'
    assert evidence['url'] == f'https://www.ozon.ru/product/{sku}/?miniapp=supermarket'
    assert evidence['selected_address'] == FIRST_ADDRESS and evidence['photo_candidates'] == [cover]
    assert {key: evidence['nutrition'][key] for key in ('basis','kcal','protein','fat','carbs')} == {
        'basis':'100ml','kcal':42,'protein':0,'fat':0,'carbs':10}
    cursor, = result.browser_evidence['pagination']
    assert cursor['processed_product_ids'] == cursor['unresolved_product_ids'] == [sku]


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['sku', 'missing_name', 'ambiguous_name', 'assorted', 'conflicting_fresh',
                                   'conflicting_gallery', 'outside_query'])
async def test_ozon_fields_require_exact_pdp_identity_without_changing_visible_offers(fault):
    provider = BackgroundOzon(SimpleNamespace())
    sku = '688374530'

    async def page(path):
        if not path.startswith('/product/'):
            return catalog()
        data = catalog(FIRST_ADDRESS, sku)
        widgets = data['widgetStates']
        if fault == 'sku':
            widgets['webDetailSKU-1'] = json.dumps({'isFresh':True, 'text':'Артикул: 688374531'})
        elif fault == 'missing_name':
            del widgets['webProductHeading-1']
        elif fault == 'ambiguous_name':
            widgets['webProductHeading-2'] = json.dumps({'title':'Напиток Cola 2 л'})
        elif fault == 'assorted':
            widgets['webProductHeading-1'] = json.dumps({'title':'Напиток Cola в ассортименте 1 л'})
        elif fault == 'conflicting_fresh':
            widgets['webDetailSKU-2'] = json.dumps({'isFresh':False, 'text':f'Артикул: {sku}'})
        elif fault == 'conflicting_gallery':
            widgets['webGallery-1'] = json.dumps({'sku':'688374531','coverImage':'https://ir.ozone.ru/s3/other.webp'})
        else:
            widgets['webProductHeading-1'] = json.dumps({'title':'Мыло для рук 200 г'})
        return data

    provider.page = page
    result = await provider.read_catalog(SearchRequest(query='кола', location=LOCATION))

    assert len(result.offers) == int(fault in {'missing_name', 'assorted', 'conflicting_fresh', 'conflicting_gallery'})
    assert [offer.catalog_product_id for offer in result.catalog_price_evidence] == ([sku] if fault=='outside_query' else [])
    evidence = result.browser_evidence['ozon_card_fields']
    assert set(evidence) == ({sku} if fault in {'conflicting_gallery', 'outside_query'} else set())
    if fault == 'conflicting_gallery':
        assert evidence[sku]['photo_candidates'] == []


@pytest.mark.asyncio
async def test_conflicting_native_nutrition_preserves_exact_photo_and_visible_price():
    provider = BackgroundOzon(SimpleNamespace())
    sku = '688374530'
    cover = 'https://ir.ozone.ru/s3/cola.webp'

    async def page(path):
        if not path.startswith('/product/'):
            return catalog()
        data = catalog(FIRST_ADDRESS, sku)
        data['widgetStates']['webGallery-1'] = json.dumps({'sku':sku, 'coverImage':cover})
        data['widgetStates']['webNutritionInfo-1'] = json.dumps({'valuesSubtitle':'На 100 мл', 'values':[
            {'label':'ккал','value':'42'}, {'label':'белки','value':'0'}, {'label':'жиры','value':'0'},
            {'label':'углеводы','value':'10'}, {'label':'углеводы','value':'12'},
        ]})
        return data

    provider.page = page
    result = await provider.read_catalog(SearchRequest(query='кола', location=LOCATION))

    offer, = result.offers
    assert offer.price_rub == 79 and offer.nutrition.basis == 'unknown'
    assert saved_photo(offer)['images'] == [cover]
    fields = result.browser_evidence['ozon_card_fields'][sku]
    assert fields['nutrition']['basis'] == 'unknown' and fields['photo_candidates'] == [cover]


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


@pytest.fixture
def three_product_listing():
    listing = catalog()
    tile = json.loads(listing['widgetStates']['tileGridDesktop-1'])['items'][0]
    ids = ['688374530', '688374531', '688374532']
    listing['widgetStates']['tileGridDesktop-1'] = json.dumps({'items':[tile | {'sku':sku} for sku in ids]})
    listing['widgetStates']['infiniteVirtualPaginator-1'] = json.dumps({'nextPage':''})
    return ids, listing


@pytest.mark.asyncio
@pytest.mark.parametrize('failure,code,status', [
    (CatalogHTTPError(503, 'private technical error'), 'catalog_read_failed', 503),
    (CatalogHTTPError(None, 'private technical error'), 'catalog_read_failed', None),
    (CatalogFormatError('private technical error'), 'schema_changed', None),
    (NetworkBlocked('private technical error'), 'catalog_read_failed', None),
    (TimeoutError('private technical error'), 'catalog_read_failed', None),
    (BrokenPipeError('private technical error'), 'catalog_read_failed', None),
])
async def test_technical_detail_failure_preserves_prefix_and_retries_failed_sku(
        tmp_path, three_product_listing, failure, code, status):
    ids, listing = three_product_listing
    provider = BackgroundOzon(SimpleNamespace())
    calls = []

    async def failed_page(path):
        calls.append(path)
        if not path.startswith('/product/'):
            return listing
        sku = path.split('/')[2]
        if sku == ids[1]:
            raise failure
        return catalog(FIRST_ADDRESS, sku)

    provider.page = failed_page
    request = SearchRequest(query='кола', location=LOCATION)
    first = await provider.read_catalog(request)
    cursor, = first.browser_evidence['pagination']
    assert first.status == 'partial' and first.error_code == code
    assert [offer.id for offer in first.offers] == ids[:1]
    preserved = first.offers[0].model_dump()
    assert cursor['processed_product_ids'] == ids[:1]
    assert cursor['unresolved_product_ids'] == []
    assert cursor['next_page'] == 1 and cursor['next_detail_offset'] == 1
    assert cursor['read_failure'] == {'stage':'product', 'code':code, 'product_id':ids[1],
                                     **({'http_status':status} if status is not None else {})}
    assert 'private technical error' not in first.model_dump_json()
    assert [path.split('/')[2] for path in calls if path.startswith('/product/')] == ids[:2]
    saved = CatalogQueue(tmp_path).record(request, cursor)
    assert saved['status'] == 'paused' and saved['last_error'] == code
    assert saved['unique_products_read'] == 1 and saved['retry_after'] > saved['last_attempt']

    # Replay the adapter on a subsequent permitted attempt; the durable queue
    # keeps its normal cooldown, rather than treating the failed SKU as done.
    reopened = BackgroundOzon(SimpleNamespace())
    reopened.continuation_state = CatalogQueue(tmp_path).get(saved['id'])['state']
    calls.clear()

    async def recovered_page(path):
        calls.append(path)
        return catalog(FIRST_ADDRESS, path.split('/')[2]) if path.startswith('/product/') else listing

    reopened.page = recovered_page
    continued = await reopened.read_catalog(request)
    tail, = continued.browser_evidence['pagination']
    assert [offer.id for offer in continued.offers] == ids[1:]
    assert tail['processed_product_ids'] == ids[1:] and tail['next_page'] is None
    assert [path.split('/')[2] for path in calls if path.startswith('/product/')] == ids[1:]
    assert first.offers[0].model_dump() == preserved


@pytest.mark.asyncio
async def test_card_http_404_is_read_without_price_or_stock_inference(three_product_listing):
    ids, listing = three_product_listing
    provider = BackgroundOzon(SimpleNamespace())
    calls = []

    async def page(path):
        calls.append(path)
        if not path.startswith('/product/'):
            return listing
        sku = path.split('/')[2]
        if sku == ids[1]:
            raise CatalogHTTPError(404)
        return catalog(FIRST_ADDRESS, sku)

    provider.page = page
    result = await provider.read_catalog(SearchRequest(query='кола', location=LOCATION))
    cursor, = result.browser_evidence['pagination']
    assert result.error_code is None and 'read_failure' not in cursor
    assert [offer.id for offer in result.offers] == [ids[0], ids[2]]
    assert all(offer.availability == 'unknown' and offer.stock is None for offer in result.offers)
    assert cursor['processed_product_ids'] == ids and cursor['unresolved_product_ids'] == ids[1:2]
    assert cursor['next_page'] is None and result.browser_evidence['detail_failures'] == 1
    assert [path.split('/')[2] for path in calls if path.startswith('/product/')] == ids


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [CatalogAccessBlocked(status) for status in (401, 403, 429)]
                         + [CatalogHTTPError(status) for status in (401, 403, 429)])
async def test_detail_access_refusal_still_stops_the_session(three_product_listing, error):
    ids, listing = three_product_listing
    provider = BackgroundOzon(SimpleNamespace())
    calls = []

    async def page(path):
        calls.append(path)
        if not path.startswith('/product/'):
            return listing
        sku = path.split('/')[2]
        if sku == ids[1]:
            raise error
        return catalog(FIRST_ADDRESS, sku)

    provider.page = page
    with pytest.raises(CatalogAccessBlocked) as caught:
        await provider.read_catalog(SearchRequest(query='кола', location=LOCATION))
    assert caught.value.http_status == error.http_status
    assert [path.split('/')[2] for path in calls if path.startswith('/product/')] == ids[:2]
