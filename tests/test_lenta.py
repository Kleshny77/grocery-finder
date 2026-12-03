import asyncio
from types import SimpleNamespace

import httpx
import pytest

from grocery.lenta import Lenta, directory_groups, match_hub, parse_product
from grocery.models import SearchRequest, SourceResult, now
from grocery.selected_refresh import LentaSelected, refresh
from grocery.transport import NetworkBlocked


DIRECTORY = dict(id='0516', address='9-я Парковая, 68к5', cityName='Москва', lat=55.808247,
                 long=37.799324, type='supermarket')
HUB = dict(id=1515, aliasId=516, address='Москва, 9-я Парковая, 68к5', shopType='SM', distance=0)
REQ = SearchRequest(query='творог', mode='price',
                    location={'latitude':DIRECTORY['lat'], 'longitude':DIRECTORY['long'], 'radius_m':1000})


def test_maps_all_distinct_local_points_and_rejects_another_nearest_hub():
    groups = directory_groups([DIRECTORY, dict(DIRECTORY, id='1371'),
                              dict(DIRECTORY, id='far', lat=55.9)], REQ)
    assert len(groups) == 1 and len(groups[0]) == 2
    assert match_hub(groups[0], [HUB], REQ).id == '1515'
    assert match_hub(groups[0], [dict(HUB, aliasId=1378)], REQ) is None
    assert match_hub(groups[0], [dict(HUB, distance=1500)], REQ) is None
    assert match_hub(groups[0], [dict(HUB, distance=None)], REQ) is None


def test_price_context_units_and_loyalty_stay_explicit():
    store = match_hub([DIRECTORY], [HUB], REQ)
    raw = dict(id=123, storeId=1515, name='Творог 200 г', count=10,
               prices=dict(price=11499, priceRegular=13689, isLoyaltyCardPrice=True))
    offer = parse_product(raw, store, now(), REQ.query)
    assert offer.price_rub == 114.99 and offer.unit_price == 574.95
    assert offer.sales_channel == 'lenta_online_pickup' and offer.requires_loyalty
    assert offer.stock is None and offer.availability == 'unknown'
    assert offer.nutrition.basis == 'unknown'
    assert parse_product(dict(raw, storeId=326), store, now(), REQ.query) is None
    assert parse_product(dict(raw, features={'isWeight':True}), store, now(), REQ.query) is None


def test_empty_query_is_not_confused_with_unavailable_catalog():
    class Transport:
        def __init__(self, catalog_has_products):
            self.catalog_has_products = catalog_has_products

        async def cached_json(self, url, **kwargs):
            return {'hubs': [HUB]} if url.endswith('/hub') else {'stores': [DIRECTORY]}

        async def json(self, url, params):
            if 'query' not in params and self.catalog_has_products:
                return {'items': [{'id': 'unrelated'}], 'total': 1}
            return {'items': [], 'total': 0}

    empty = asyncio.run(Lenta(Transport(False)).search(REQ))
    no_match = asyncio.run(Lenta(Transport(True)).search(REQ))
    assert empty.browser_evidence['branches'][0]['state'] == 'empty_catalog'
    assert no_match.browser_evidence['branches'][0]['state'] == 'no_matches'
    assert not empty.offers and not no_match.offers


@pytest.mark.asyncio
@pytest.mark.parametrize('hub_type,store_format', [('SM','supermarket'), ('HM',None)])
async def test_search_window_counts_unique_local_skus_and_hides_mixed_total(hub_type, store_format):
    class Transport:
        async def cached_json(self, url, **kwargs):
            return {'hubs': [dict(HUB, shopType=hub_type)]} if url.endswith('/hub') else {'stores': [DIRECTORY]}

        async def json(self, url, params):
            row = dict(id=123, storeId=1515, categoryId=10, name='Творог 200 г', prices={'price':10000})
            return {'items': [row, row, dict(row, id=124, storeId=999, categoryId=20)], 'total': 3}

    result = await Lenta(Transport()).search(REQ)
    branch, = result.browser_evidence['branches']
    assert branch['store_format'] == store_format
    assert branch['search_window'] == {'source_reported_count': None, 'unique_candidate_skus': 1,
                                       'category_candidate_counts': {'10': 1}}


def test_native_fallback_replaces_empty_message_and_preserves_partial_scope(monkeypatch, tmp_path):
    class Transport:
        runtime = tmp_path
        async def cached_json(self, url, **kwargs):
            return {'hubs': [HUB]} if url.endswith('/hub') else {'stores': [DIRECTORY]}
        async def json(self, url, params):
            return {'items': [], 'total': 0}

    class Native:
        def __init__(self, transport, targets):
            assert len(targets) == 1 and targets[0][0].id == '1515'
        async def search(self, request):
            return SourceResult(source='lenta', status='partial', truncated=True,
                message='Нативный каталог: прочитана первая страница.',
                browser_evidence={'branches':[{'store_id':'1515','state':'no_matches'}]})

    monkeypatch.setattr('grocery.lenta_native.LentaNative', Native)
    result = asyncio.run(Lenta(Transport()).search(REQ))
    branch = result.browser_evidence['branches'][0]
    assert branch['state'] == 'no_matches' and branch['integration_state'] == 'empty_catalog'
    assert branch['message'] == 'Нативный каталог: прочитана первая страница.'
    assert result.truncated


@pytest.mark.asyncio
async def test_selected_lenta_reads_keep_working_after_one_sku_fails(monkeypatch):
    store = match_hub([DIRECTORY], [HUB], REQ)

    def item(sku, branch=1515):
        return {'id':sku, 'storeId':branch, 'name':f'Творог {sku} 200 г',
                'prices':{'price':11499, 'priceRegular':13689}}

    saved = [parse_product(item(sku), store, now(), REQ.query) for sku in (101, 102, 103, 104)]

    class Transport:
        async def json(self, url, params):
            if not url.endswith('/items'):
                req = httpx.Request('GET', url)
                raise httpx.HTTPStatusError('Missing detail', request=req,
                                            response=httpx.Response(404, request=req))
            if params['query'] == saved[0].name:
                raise httpx.ReadTimeout('First SKU timed out')
            if params['query'] == saved[1].name:
                return {'items': [item(102)]}
            return {'items': [], 'total': 999}

    async def native_search(self, items):
        return await self.read_catalog(items)

    async def native_read(self, command):
        if command['action'] == 'stores':
            return {'items':[{'id':6303, 'alias':'0516', 'features':['PICKUP'],
                              'addressFull':store.address, 'coordinates':{
                                  'latitude':store.latitude, 'longitude':store.longitude,
                              }}]}
        if command['action'] == 'select':
            return {'type':'pickup', 'storeId':6303}
        if command['query'] == saved[0].name:
            raise NetworkBlocked('First SKU rejected')
        if command['query'] == saved[2].name:
            raw = item(103, '0516')
            raw['prices'].update(cost=11499, costRegular=13689)
            raw['units'] = {'saleUnit':'шт', 'saleUnitQuantity':1}
            return {'items':[raw]}
        return {'items':[], 'total':999}

    monkeypatch.setattr(LentaSelected, 'search', native_search)
    monkeypatch.setattr(LentaSelected, 'read', native_read)
    engine = SimpleNamespace(transport=Transport(), search_lock=asyncio.Lock())
    result = await refresh(engine, saved, REQ)

    assert [row['status'] for row in result['items']] == [
        'network_blocked', 'refreshed', 'refreshed', 'sku_not_in_results',
    ]
    assert result['items'][2]['current']['store']['id'] == store.id
    missing = result['items'][3]
    assert missing['current'] is None
    assert missing['observation']['state'] == 'unread'
    assert not missing['observation']['price_fresh']


@pytest.mark.asyncio
@pytest.mark.parametrize('branch, minimum, expected', [
    (1515,1,'unconfirmed'), (326,1,'context_changed'), (1515,2,'unconfirmed'),
])
async def test_selected_lenta_prefers_exact_card_and_respects_pickup_quantity(branch, minimum, expected):
    from grocery.selected_refresh import read_lenta
    store = match_hub([DIRECTORY], [HUB], REQ)
    row = {'id':123,'storeId':1515,'name':'Творог 200 г','prices':{'price':11499}}
    old = parse_product(row, store, now(), REQ.query)
    detail = dict(row, storeId=branch, count=0,
                  saleLimit={'minSaleQuantity':minimum,'maxSaleQuantity':0,'foldQuantity':1})

    class Transport:
        async def json(self, url, params):
            assert url.endswith('/catalog/v1/items/123')
            assert params == {'stores':'1515','channel':'locc','retailBrand':'lo'}
            return detail

    current, status = await read_lenta(Transport(), old)
    assert status == expected
    if branch==1515 and minimum==1:
        assert current.availability == 'unavailable' and current.stock is None
        assert current.price_rub == 114.99 and current.store_context_verified
        assert current.price_context_method == 'lenta_exact_item_store_readback'
    else:
        assert current is None
