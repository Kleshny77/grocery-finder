import asyncio
from types import SimpleNamespace

import httpx
import pytest

from grocery.lenta import Lenta, directory_groups, match_hub, parse_product, parse_product_detail
from grocery.models import SearchRequest, SourceResult, Store, now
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
    assert match_hub(groups[0], [dict(HUB, address='Москва, 9-я Парковая, 68к6')], REQ) is None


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
    assert parse_product(dict(raw, saleLimit={'minSaleQuantity':2}), store, now(), REQ.query) is None
    assert parse_product(dict(raw, prices={'price':10000, 'isQuantPrice':True}), store, now(), REQ.query) is None


@pytest.fixture
def weighted_lenta_item():
    # Sanitized list and exact-card observations for SKU 516648 in branch 326.
    store = Store(id='326', name='Лента', address='Москва, Измайловский проезд, 3, стр. 2')
    return store, {
        'id': 516648, 'storeId': 326, 'name': 'Сыр КИПРИНО Томленое молоко 50%, без змж, весовой',
        'weight': {'gross': 300, 'net': 300, 'package': ''}, 'count': 34,
        'prices': {'cost': 112499, 'price': 33750, 'costRegular': 147369, 'priceRegular': 44211,
                   'isLoyaltyCardPrice': True, 'isPromoactionPrice': True},
    }


@pytest.mark.parametrize('exact', [False, True], ids=['listing', 'exact_card'])
def test_lenta_accepts_correlated_weighted_price_with_separate_estimate(weighted_lenta_item, exact):
    store, raw = weighted_lenta_item
    observed_at = now()
    if exact:
        from grocery.offer_state import catalog_availability_observation

        raw['features'] = {'isWeight': True}
        raw['saleLimit'] = {'foldQuantity': 1, 'maxSaleQuantity': 34, 'minSaleQuantity': 1}
        offer = parse_product_detail(raw, store, observed_at, 'молоко')
        assert offer.price_context_method == 'lenta_exact_item_store_readback'
        available = catalog_availability_observation(offer.model_dump())
        assert available['state'] == 'available' and available['fresh']
        assert available['observed_at'] == observed_at and available['physical_stock_verified'] is False
    else:
        raw['isWeight'] = True
        offer = parse_product(raw, store, observed_at, 'молоко', offset=40, limit=40)

    assert offer.store.id == '326' and offer.store_context_verified
    assert offer.id == offer.catalog_product_id == '516648'
    assert offer.name == raw['name'] and offer.observed_at == observed_at
    assert offer.sales_channel == 'lenta_online_pickup' and offer.requires_loyalty
    assert offer.price_basis == 'kg' and offer.amount is None
    assert offer.price_rub == offer.unit_price == 1124.99 and offer.unit_price_unit == 'kg'
    assert offer.regular_price_rub == 1473.69
    weight = offer.metrics['weight_price']
    assert (weight['display_price_rub'], weight['display_mass_g']) == (1124.99, 1000)
    assert (weight['estimated_piece_rub'], weight['estimated_piece_g']) == (337.50, 300)
    assert offer.stock is None and offer.availability == 'unknown'


def test_lenta_weighted_rounding_allows_half_kopeck_without_an_unpublished_regular_price(weighted_lenta_item):
    store, raw = weighted_lenta_item
    raw.update(isWeight=True, weight={'net': 250}, prices={'cost': 112498, 'price': 28125})
    offer = parse_product(raw, store, now(), 'молоко')
    assert offer.price_basis == 'kg' and offer.price_rub == 1124.98
    assert offer.regular_price_rub is None
    assert offer.metrics['weight_price']['estimated_piece_rub'] == 281.25


@pytest.mark.parametrize('changes', [
    pytest.param({'storeId': 999}, id='foreign_store'),
    pytest.param({'prices': {'price': 33751}}, id='wrong_portion'),
    pytest.param({'prices': {'priceRegular': 44212}}, id='wrong_regular_portion'),
    pytest.param({'prices': {'priceRegular': None}}, id='missing_regular_pair'),
    pytest.param({'weight': {'gross': 300}}, id='only_gross_weight'),
    pytest.param({'weight': {'net': 1000}, 'prices': {'price': 112499, 'priceRegular': 147369}},
                 id='indistinguishable_kg_and_portion'),
    pytest.param({'weight': {'net': 999}, 'prices': {'cost': 100, 'price': 100,
                                                   'costRegular': None, 'priceRegular': None}},
                 id='indistinguishable_amounts_after_rounding'),
    pytest.param({'prices': {'cost': 112499.1}}, id='noninteger_cost'),
    pytest.param({'features': {'isWeight': False}}, id='conflicting_weight_flag'),
    pytest.param({'saleLimit': {'minSaleQuantity': 2}}, id='quantity_terms'),
])
def test_lenta_rejects_weighted_price_without_exact_branch_and_basis(weighted_lenta_item, changes):
    store, raw = weighted_lenta_item
    raw['isWeight'] = True
    prices = raw['prices'] | changes.get('prices', {})
    raw.update(changes, prices=prices)
    assert parse_product(raw, store, now(), 'молоко') is None
    assert parse_product_detail(raw, store, now(), 'молоко') is None


@pytest.mark.parametrize('field', ['large', 'pathLarge', 'pathOriginal'])
def test_lenta_keeps_the_native_photo_on_exact_pickup_cards(field):
    store = match_hub([DIRECTORY], [HUB], REQ)
    url = 'https://cdn.api.lenta.com/resample/webp/900x900/photo/123/package.png'
    row = dict(id=123, storeId=1515, name='Творог 200 г', prices={'price': 11499},
               images=[{'id': 123, field: url}])
    offer = parse_product_detail(row, store, now(), REQ.query)
    assert offer.metrics['product_photo']['images'] == [url]
    assert offer.nutrition.basis == 'unknown'
    assert offer.availability == 'unknown'
    assert parse_product_detail({**row, 'storeId': 326}, store, now(), REQ.query) is None


def test_pickup_hub_accepts_official_address_with_reordered_road_type():
    directory = dict(DIRECTORY, address='пр-д Измайловский 3 стр.2')
    hub = dict(HUB, address='Москва, Измайловский пр-д, 3, стр. 2')
    assert match_hub([directory], [hub], REQ).id == '1515'
    assert match_hub([directory], [dict(hub, address='Москва, Измайловский проезд, 3, стр. 1')], REQ) is None
    assert match_hub([directory], [dict(hub, address='Москва, Измайловская улица, 3, стр. 2')], REQ) is None


def test_empty_query_is_not_confused_with_unavailable_catalog():
    class Transport:
        def __init__(self, catalog_has_products):
            self.catalog_has_products = catalog_has_products

        async def cached_json(self, url, **kwargs):
            return {'hubs': [HUB]} if url.endswith('/hub') else {'stores': [DIRECTORY]}

        async def json(self, url, params):
            if 'query' not in params and self.catalog_has_products:
                return {'items': [{'id': 'unrelated', 'storeId':1515}], 'total': 1}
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
async def test_rate_limit_does_not_trigger_pickup_fallback(monkeypatch, tmp_path):
    class Transport:
        runtime = tmp_path

        async def cached_json(self, url, **kwargs):
            return {'hubs': [HUB]} if url.endswith('/hub') else {'stores': [DIRECTORY]}

        async def json(self, url, params):
            request = httpx.Request('GET', url)
            raise httpx.HTTPStatusError('Rate limited', request=request,
                                        response=httpx.Response(429, request=request))

    def unexpected_fallback(*args):
        pytest.fail('A rate-limited branch must not start a fallback session')

    monkeypatch.setattr('grocery.lenta_native.LentaNative', unexpected_fallback)
    result = await Lenta(Transport()).search(REQ)
    branch, = result.browser_evidence['branches']
    assert branch['stop_reason'] == 'rate_limited' and branch['state'] == 'unavailable'
    assert not result.browser_evidence['pagination']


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
    (1515,1,'unconfirmed'), (326,1,'context_changed'), (1515,2,'availability_only'),
])
async def test_selected_lenta_prefers_exact_card_and_respects_pickup_quantity(branch, minimum, expected):
    from grocery.offer_state import catalog_availability_observation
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
    elif expected=='availability_only':
        assert current.price_is_reference_only and current.observed_at == old.observed_at
        assert current.stock is None and current.availability == 'unknown'
        assert catalog_availability_observation(current.model_dump())['state']=='unavailable'
    else:
        assert current is None


@pytest.mark.asyncio
@pytest.mark.parametrize(('case','outcome'), [
    ('price','refreshed'), ('zero_pickup','unavailable'), ('wrong_branch','context_changed'),
    ('wrong_variant','identity_changed'), ('bundle_price','availability_only'), ('missing','product_page_missing'),
    ('price_missing','availability_only'), ('invalid_price_shape','availability_only'),
    ('zero_without_price','availability_only'),
    ('count_only_without_price','unconfirmed'), ('wrong_variant_without_price','unconfirmed'),
    ('forbidden','network_blocked'), ('rate_limited','network_blocked'),
])
async def test_due_lenta_wishlist_uses_one_exact_pickup_read_and_preserves_choice(tmp_path,monkeypatch,case,outcome):
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.lenta import parse_product_detail
    from grocery.wishlist import install, key_of

    store = match_hub([DIRECTORY],[HUB],REQ)
    item = {'id':123,'storeId':1515,'name':'Творог малина 200 г',
            'prices':{'price':11499,'priceRegular':13999}}
    fresh = parse_product_detail(dict(item,id=124),store,now(),REQ.query).model_dump()
    outdated = parse_product_detail(item,store,'2026-01-01T10:00:00+00:00',REQ.query).model_dump()
    unsupported = parse_product(dict(item,id=125),store,outdated['observed_at'],REQ.query).model_dump()
    branch_candidate = {**outdated,'id':'126','catalog_product_id':'126','price_context_method':'lenta_exact_item_store_readback'}
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = install(app,engine)
    state = app.state.wishlist
    token = state.register('lenta-pickup',[fresh,unsupported,branch_candidate,outdated],'Проверка')
    key = key_of(outdated)
    selected = [key_of(row) for row in (fresh,unsupported,branch_candidate)]
    state.import_selection('lenta-pickup',token,selected,1)
    calls = []

    async def exact(url, *, params):
        calls.append(url)
        assert url.endswith('/catalog/v1/items/123')
        assert params=={'stores':'1515','channel':'locc','retailBrand':'lo'}
        if case in {'missing','forbidden','rate_limited'}:
            error = {'missing':404,'forbidden':403,'rate_limited':429}[case]
            response = httpx.Response(error,request=httpx.Request('GET',url), headers={'Retry-After':'1800'} if error==429 else {})
            response.raise_for_status()
        count = 0 if case in {'zero_pickup','zero_without_price'} else 6
        price = {} if case=='price_missing' or case.endswith('_without_price') else {'price':11999,'priceRegular':13999}
        if case=='invalid_price_shape':
            price = ['price',11999]
        limits = {} if case=='count_only_without_price' else {'minSaleQuantity':2 if case=='bundle_price' else 1,
                                                               'maxSaleQuantity':count,'foldQuantity':1}
        return {**item,'storeId':326 if case=='wrong_branch' else 1515,
                'name':'Творог вишня 200 г' if case.startswith('wrong_variant') else item['name'],
                'prices':price,'count':count,'saleLimit':limits}

    def unexpected_fallback(*args):
        pytest.fail('A queued exact read or access denial must not start a fallback')

    monkeypatch.setattr(engine.transport,'json',exact)
    monkeypatch.setattr('grocery.selected_refresh.LentaSelected',unexpected_fallback)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as client:
            path = '/api/wishlist/refresh-due-prices'
            headers = {'Idempotency-Key':'lenta-pickup-wishlist-1'}
            empty = (await client.post(path,headers=headers)).raise_for_status().json()
            assert empty['status']=='not_due' and not calls
            state.import_selection('lenta-pickup',token,[*selected,key],2)
            start = (await client.post(path,headers=headers)).raise_for_status().json()
            poll = '/api/wishlist/jobs/'+start['job_id']
            result = (await client.get(poll)).raise_for_status().json()
            repeated = (await client.post(path,headers=headers)).raise_for_status().json()
            assert len(calls)==1 and repeated['job_id']==start['job_id']
            assert result['check_summary']['outcomes']=={key:outcome}
            assert result['check_summary']['price_read']==int(case in {'price','zero_pickup'})
            saw_availability = outcome in {'refreshed','unavailable','availability_only'}
            assert result['check_summary']['availability_read']==int(saw_availability)

            if outcome=='network_blocked':
                assert engine.catalog_queue.source_retry_after('lenta')>0
                manual = (await client.post('/api/wishlist/refresh',json={'keys':[key]})).raise_for_status().json()
                manual = (await client.get('/api/wishlist/jobs/'+manual['job_id'])).raise_for_status().json()
                assert manual['check_summary']['outcomes']=={key:'network_blocked'} and len(calls)==1
            view = (await client.get('/api/wishlist')).raise_for_status().json()
            saved = next(row for row in view['items'] if row['key']==key)
            assert saved['disposition']=='wishlist' and not saved.get('online_stock_check')
            offer = saved['current'] or saved['original']
            assert offer['fulfillment']=='pickup' and offer['stock'] is None
            assert saved['observation']['physical_stock_guaranteed'] is False
            if saw_availability:
                stock = saved['observation']['catalog_availability']
                assert stock['fresh'] and not stock['physical_stock_verified']
                expected_stock = 'unavailable' if case in {'zero_pickup','zero_without_price'} else 'available'
                assert stock['state']==expected_stock
            else:
                assert 'catalog_availability' not in saved['observation']
            if case in {'price','zero_pickup'}:
                assert offer['price_rub']==119.99 and offer['observed_at']!=outdated['observed_at']
                assert saved['observation']['availability_observation']['state']==(
                    'unavailable' if case=='zero_pickup' else 'unknown')
            else:
                assert offer['price_rub']==114.99 and offer['observed_at']==outdated['observed_at']
                assert saved['observation']['price_fresh'] is False
                if outcome=='availability_only':
                    assert offer['price_is_reference_only'] and not saved['recommendation_eligible']
                    assert stock['observed_at'] > offer['observed_at']
    finally:
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault,expected_status', [
    (None, None), ('after_snapshot_expired',None), ('short','pagination_unverified'), ('foreign','context_unverified'),
    ('overlap','index_restarted'), ('reordered','index_restarted'), ('new_total','index_restarted'),
])
async def test_addressed_pickup_continuation_through_http(tmp_path, monkeypatch, fault, expected_status):
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    engine = Engine(tmp_path)
    offsets = []

    def item(sku):
        return {'id':sku, 'storeId':1515, 'categoryId':10, 'name':f'Творог {sku} 200 г',
                'prices':{'price':10000}, 'saleLimit':{'minSaleQuantity':2 if sku == 12 else 1}}

    async def cached_json(url, **kwargs):
        return {'hubs': [HUB]} if url.endswith('/hub') else {'stores': [DIRECTORY]}

    async def read_json(url, params):
        assert params['stores'] == '1515' and params['channel'] == 'locc' and params['limit'] == 10
        offset = params['offset']
        offsets.append(offset)
        if not offset:
            ids = list(range(1,11))
            if fault == 'reordered' and len(offsets) == 2:
                ids.reverse()
            return {'items':[item(sku) for sku in ids], 'total':12}
        if fault == 'short':
            return {'items':[item(11)], 'total':12}
        if fault == 'foreign':
            return {'items':[item(11), dict(item(12), storeId=99)], 'total':12}
        if fault == 'overlap':
            return {'items':[item(10), item(11)], 'total':12}
        if fault == 'new_total':
            return {'items':[item(11), item(12), item(13)], 'total':13}
        return {'items':[item(11), item(12)], 'total':12}

    monkeypatch.setattr(engine.transport, 'cached_json', cached_json)
    monkeypatch.setattr(engine.transport, 'json', read_json)
    app = FastAPI()
    app.post('/api/search')(engine.search)
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            result = (await client.post('/api/search', json=REQ.model_dump() | {
                'sources':['lenta'], 'per_source_limit':10,
            })).json()
            search_id = result['search_id']
            if fault == 'after_snapshot_expired':
                engine.search_snapshots.clear()
                queued = (await client.get('/api/catalog-queue')).json()['cursors']
                continuation = (await client.post('/api/catalog-queue/continue',
                    json={'queue_id':queued[0]['id']})).json()
                while continuation.get('status') == 'running':
                    continuation = (await client.get(f"/api/catalog-queue/jobs/{continuation['job_id']}")).json()
                search_id = continuation['search_id']
            else:
                continuation = (await client.post(f'/api/search/{search_id}/continue',
                    json={'source':'lenta', 'store_id':'1515'})).json()
            progress = (await client.get('/api/catalog-progress')).json()
        queue, = engine.catalog_queue.rows()
        catalog_pass, = progress['passes']
        assert not queue['full_assortment_verified'] and not catalog_pass['full_assortment_verified']
        assert catalog_pass['scope'] == 'search_results'
        if expected_status:
            assert continuation['status'] == expected_status
            assert not catalog_pass['complete']
            assert catalog_pass['unique_products_read'] == 10
            if expected_status == 'index_restarted':
                assert queue['state']['next_offset'] == 0 and not queue['seen_ids']
            else:
                assert queue['state']['next_offset'] == 10 and queue['last_error'] == expected_status
        else:
            assert continuation['continuation']['pages_read'] == 1
            assert queue['status'] == 'complete' and queue['unique_products_read'] == 12
            assert queue['unresolved_ids'] == ['12']
            assert queue['unresolved_reasons'] == {'12':'price_terms_unverified'}
            assert catalog_pass['complete']
            assert catalog_pass['categories'] == [
                {'category_id':'10','observed_unique_skus':12,'expected_skus':None},
            ]
            offers = engine._get_snapshot(search_id).results[0].offers
            page_two = next(offer for offer in offers if offer.id == '11')
            assert 'offset=10' in page_two.evidence_urls[0]
            assert page_two.sales_channel == 'lenta_online_pickup' and page_two.stock is None
            assert all(offer.id != '12' for offer in offers)
        assert offsets == ([0,0] if fault == 'reordered' else [0,0,10])
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault,expected_status', [
    (None, None), ('late_variant_change', 'index_restarted'), ('menu_changed','index_restarted'),
    ('wrong_category', 'lenta_category_membership_unverified'), ('capped', 'lenta_category_window_unverified'),
])
async def test_lenta_category_uses_addressed_publisher_filter_and_terminal_head(tmp_path, monkeypatch, fault, expected_status):
    from grocery.engine import Engine
    from tests.test_magnolia_category import category_api

    calls = []
    engine = Engine(tmp_path)
    menu = [{'id':3,'name':'Молочные продукты','parentId':0,'level':1},
            {'id':128,'name':'Молоко','parentId':3,'level':2},
            {'id':25733,'name':'Молоко пастеризованное','parentId':128,'level':3},
            {'id':99,'name':'Другой раздел','parentId':0,'level':1}]

    async def cached_json(url, **kwargs):
        return {'hubs': [HUB]} if url.endswith('/hub') else {'stores': [DIRECTORY]}

    async def read_json(url, params):
        assert params['stores'] == '1515' and params['channel'] == 'locc'
        if url.endswith('/categories'):
            assert 'query' not in params
            return {'categories':menu}
        assert url.endswith('/items')
        assert 'query' not in params and params['categoryId'] == 128 and params['limit'] == 40
        offset = params['offset']
        calls.append(offset)
        total = 1000 if fault == 'capped' else 41
        rows = [{'id':sku,'storeId':1515,'categoryId':3,'isWeight':False,
                 'name':f'Молоко {sku} 200 г','prices':{'price':10000}}
                for sku in range(offset+1,min(offset+40,total)+1)]
        if fault == 'wrong_category' and offset:
            rows[0]['categoryId'] = 99
        if calls == [0,0,40,0]:
            rows[0]['prices']['price'] = 12000
            if fault == 'late_variant_change':
                rows[0]['name'] = 'Молоко 1 400 г'
        return {'items':rows,'total':total}

    monkeypatch.setattr(engine.transport,'cached_json',cached_json)
    monkeypatch.setattr(engine.transport,'json',read_json)
    try:
        async with category_api(engine) as api:
            async def submit(body):
                result = (await api.post('/api/catalog-queue/continue',json=body)).raise_for_status().json()
                while result.get('status') == 'running':
                    result = (await api.get(f"/api/catalog-queue/jobs/{result['job_id']}")).raise_for_status().json()
                return result

            location = REQ.location.model_dump() | {'address':DIRECTORY['address']}
            menu_result = await submit({'lenta_category':{'store_id':'1515','location':location},'max_requests':3})
            assert menu_result['status'] == 'lenta_menu_observed'
            assert menu_result['menu_sections'] == 4 and not calls and not engine.catalog_queue.rows()
            async def menu_progress(store_id='1515'):
                result = await api.get('/api/catalog-progress',params={'lenta_store_id':store_id})
                return result.raise_for_status().json()['lenta_menu']

            menu_report = await menu_progress()
            assert menu_report['menu_sha256'] == menu_result['menu_sha256']
            assert menu_report['published_sections'] == menu_report['unread_sections'] == 4
            assert menu_report['published_leaf_sections'] == 2
            assert await menu_progress('1516') is None
            section = {'store_id':'1515','location':location,'category_id':128}
            starting = await submit({'lenta_category':section,'max_requests':5})
            if fault == 'capped':
                assert starting['status'] == expected_status and starting['reported_count'] == 1000
                assert not engine.catalog_queue.rows()
                return
            assert starting['status'] == 'lenta_category_page_read' and starting['unique_products_read'] == 40
            assert starting['next_position'] == 40
            if fault == 'menu_changed':
                menu[-1]['name'] = 'Новое название другого раздела'
            engine.search_snapshots.clear()
            next_batch = await submit({'queue_id':starting['queue_id'],'max_requests':6})
            catalog, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
            progress = await menu_progress()
            assert not progress['full_assortment_verified'] and not progress['single_retailer_revision_verified']
            if fault == 'menu_changed':
                assert progress['menu_sha256'] != starting['menu_sha256']
                assert calls == [0]
            if fault is None:
                assert progress['completed_current_menu'] == 1 and progress['unread_sections'] == 3
                assert catalog['published_category']['menu_sha256'] == progress['menu_sha256']
                menu[-1]['name'] = 'Новое название другого раздела'
                await submit({'lenta_category':{'store_id':'1515','location':location},'max_requests':3})
                progress = await menu_progress()
                assert progress['completed_current_menu'] == 0 and progress['completed_previous_observation'] == 1
        assert catalog['scope'] == 'published_product_category'
        assert catalog['channel'] == 'lenta_online_pickup'
        assert catalog['published_category']['category_id'] == 128
        assert catalog['published_category']['parent_ids'] == [3]
        assert not catalog['full_assortment_verified'] and not catalog['physical_shelf_verified']
        saved = engine.catalog_queue.get(starting['queue_id'])
        if expected_status:
            assert next_batch['status'] == expected_status
            assert not catalog['complete'] and catalog['catalog_field_coverage']['price']['confirmed'] == 40
            assert saved['state']['next_offset'] == (0 if fault in {'late_variant_change','menu_changed'} else 40)
        else:
            assert calls == [0,0,40,0]
            assert saved['status'] == 'complete' and catalog['complete']
            assert catalog['published_category']['head_verified']
            fields = catalog['catalog_field_coverage']
            assert fields['assortment']['confirmed'] == fields['assortment']['total'] == 41
            assert fields['price']['confirmed'] == fields['exact_name']['confirmed'] == 41
            assert fields['availability']['confirmed'] == fields['working_photo']['confirmed'] == fields['nutrition']['confirmed'] == 0
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_lenta_background_catalog_resumes_a_section_from_the_saved_menu(tmp_path, monkeypatch):
    import time

    from grocery.background_maintenance import prepare_catalog_attempt
    from grocery.catalog_queue import CatalogQueue
    from grocery.engine import Engine
    from tests.test_magnolia_category import category_api

    engine = Engine(tmp_path)
    menu = [{'id':25,'name':'Крупы','parentId':0,'level':1},
            {'id':28,'name':'Гречка','parentId':25,'level':2},
            {'id':29,'name':'Рис','parentId':25,'level':2}]
    calls = []

    async def cached_json(url, **kwargs):
        return {'hubs':[HUB]} if url.endswith('/hub') else {'stores':[DIRECTORY]}

    async def read_json(url, params):
        assert params['stores']=='1515' and params['channel']=='locc'
        if url.endswith('/categories'):
            return {'categories':menu}
        assert url.endswith('/items') and params['categoryId'] in (28,29) and 'query' not in params
        category=params['categoryId']
        offset=params['offset']
        if category==28:
            calls.append(offset)
        total=41 if category==28 else 1000
        return {'total':total,'items':[{'id':i,'storeId':1515,'categoryId':category,'isWeight':False,
                                    'name':f'Гречка {i} 200 г','prices':{'price':10000}}
                                   for i in range(offset+1,min(offset+40,total)+1)]}

    monkeypatch.setattr(engine.transport,'cached_json',cached_json)
    monkeypatch.setattr(engine.transport,'json',read_json)
    try:
        async with category_api(engine) as api:
            async def submit(body, key):
                result = (await api.post('/api/catalog-queue/continue',json=body,
                                        headers={'Idempotency-Key':'lenta-schedule-test-'+key})).raise_for_status().json()
                while result.get('status')=='running':
                    result = (await api.get(f"/api/catalog-queue/jobs/{result['job_id']}")).raise_for_status().json()
                return result

            assert prepare_catalog_attempt(tmp_path,{}) is None
            location=REQ.location.model_dump() | {'address':DIRECTORY['address']}
            observed=await submit({'lenta_category':{'store_id':'1515','location':location},'max_requests':3},'menu')
            assert observed['status']=='lenta_menu_observed'
            state={'batches_started':0}
            initial=prepare_catalog_attempt(tmp_path,state)
            assert initial['request']['max_pages']==1 and initial['request']['max_requests']==6
            row,=engine.catalog_queue.rows()
            assert row['state']['lenta_category']['category_id']==28 and row['pages_read']==0
            # Planning again and explicitly opening the category reuse the same cursor.
            assert prepare_catalog_attempt(tmp_path,state)['request']['queue_id']==row['id']
            assert len(engine.catalog_queue.rows())==1
            existing=await submit({'lenta_category':{'store_id':'1515','location':location,'category_id':28}},'manual')
            assert existing['queue_id']==row['id'] and not calls
            first=await submit(initial['request'],initial['attempt_key'])
            assert first['continuation']['pages_read']==1 and calls==[0]
            await submit(initial['request'],initial['attempt_key'])
            assert calls==[0]
            engine.search_snapshots.clear()
            reopened=CatalogQueue(tmp_path).get(row['id'])
            assert reopened['state']['next_offset']==40 and reopened['unique_products_read']==40
            resumed=prepare_catalog_attempt(tmp_path,{'batches_started':1})
            assert resumed['request']['queue_id']==row['id']
            assert resumed['request']['expected_last_attempt']==reopened['last_attempt']
            await submit(resumed['request'],resumed['attempt_key'])
            assert calls==[0,0,40,0]
            checked=(await api.get('/api/catalog-progress?lenta_store_id=1515')).raise_for_status().json()
            assert checked['lenta_menu']['completed_current_menu']==1
            assert checked['passes'][0]['catalog_field_coverage']['price']['confirmed']==41
            following=prepare_catalog_attempt(tmp_path,{'batches_started':2})
            next_row=engine.catalog_queue.get(following['request']['queue_id'])
            assert next_row['state']['lenta_category']['category_id']==29
            await submit(following['request'],following['attempt_key'])
            stalled=engine.catalog_queue.get(next_row['id'])
            assert stalled['last_error']=='lenta_category_window_unverified' and stalled['pages_read']==0
            following=prepare_catalog_attempt(tmp_path,{'batches_started':2})
            assert engine.catalog_queue.get(following['request']['queue_id'])['state']['lenta_category']['category_id']==25
            engine.catalog_queue.pause_source('lenta',time.time()+300)
            assert prepare_catalog_attempt(tmp_path,{}) is None
            assert len(engine.catalog_queue.rows())==3
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('denied',[False,True])
async def test_lenta_background_refresh_preserves_complete_pass_until_valid_terminal_page(tmp_path,monkeypatch,denied):
    import sqlite3
    import time
    from contextlib import closing
    from datetime import datetime, timezone

    from grocery.background_maintenance import prepare_catalog_attempt, select_cursor
    from grocery.catalog_progress import CatalogProgress
    from grocery.catalog_queue import CatalogQueue, lenta_refresh_due
    from grocery.engine import Engine
    from grocery.lenta import PICKUP_CHANNEL
    from tests.test_magnolia_category import category_api

    engine = Engine(tmp_path)
    calls = []
    refresh = False
    old_stamp = time.time() - 25*3600
    menu = [{'id':28,'name':'Гречка','parentId':0,'level':1}]

    async def cached_json(url, **kwargs):
        return {'hubs':[HUB]} if url.endswith('/hub') else {'stores':[DIRECTORY]}

    async def read_json(url,params):
        if url.endswith('/categories'):
            return {'categories':menu}
        assert params['stores']=='1515' and params['channel']=='locc' and params['categoryId']==28
        offset=params['offset']
        calls.append(offset)
        if refresh and denied and offset:
            request=httpx.Request('GET',url)
            raise httpx.HTTPStatusError('Rate limited',request=request,
                response=httpx.Response(429,request=request,headers={'Retry-After':'3600'}))
        ids = list(range(2,43)) if refresh else [1,2]
        return {'total':len(ids),'items':[{'id':i,'storeId':1515,'categoryId':28,'isWeight':False,
                'name':f'Гречка {i} 200 г','prices':{'price':12900 if refresh else 9900}}
                for i in ids[offset:offset+40]]}

    monkeypatch.setattr(engine.transport,'cached_json',cached_json)
    monkeypatch.setattr(engine.transport,'json',read_json)
    progress = CatalogProgress(tmp_path)
    def saved():
        return progress.saved_pass('lenta','1515',PICKUP_CHANNEL,'раздел 28','28')

    try:
        async with category_api(engine) as api:
            async def submit(body,key):
                result=(await api.post('/api/catalog-queue/continue',json=body,
                                        headers={'Idempotency-Key':'lenta-freshness-'+key})).raise_for_status().json()
                while result.get('status')=='running':
                    result=(await api.get(f"/api/catalog-queue/jobs/{result['job_id']}")).raise_for_status().json()
                return result

            with monkeypatch.context() as earlier:
                earlier.setattr('grocery.catalog_queue.time',SimpleNamespace(time=lambda:old_stamp))
                earlier.setattr('grocery.lenta_catalog.now',lambda:datetime.fromtimestamp(old_stamp,timezone.utc).isoformat())
                response=await submit({'lenta_category':{'store_id':'1515','category_id':28,
                    'location':REQ.location.model_dump() | {'address':DIRECTORY['address']}}},'old')
            existing=engine.catalog_queue.get(response['queue_id'])
            assert existing['status']=='complete' and lenta_refresh_due(existing)==old_stamp+86400
            unread=existing | {'id':'unread','status':'pending','last_attempt':time.time(),
                               'state':existing['state'] | {'next_offset':0,'lenta_head_verified':False}}
            assert select_cursor([existing,unread],{},{},now=time.time())['id']=='unread'
            assert select_cursor([existing,unread],{},{},now=time.time(),refresh_slot=True)['id']==existing['id']
            original=saved()
            assert original['ids']==['1','2'] and original['sku_prices']['2']['price_rub']==99

            refresh = True
            first=prepare_catalog_attempt(tmp_path,{})
            assert first['request']['queue_id']==existing['id'] and first['request']['max_requests']==6
            await submit(first['request'],first['attempt_key'])
            assert saved()==original and calls==[0,0]
            await submit(first['request'],first['attempt_key'])
            assert calls==[0,0]
            engine.search_snapshots.clear()
            reopened=CatalogQueue(tmp_path).get(existing['id'])
            assert reopened['state']['next_offset']==40
            report=(await api.get('/api/catalog-progress?lenta_store_id=1515')).raise_for_status().json()['passes'][0]
            assert report['unique_products_read']==2 and report['refresh_pending']['observed_skus']==40
            tail=prepare_catalog_attempt(tmp_path,{'batches_started':1})
            result=await submit(tail['request'],tail['attempt_key'])
            if denied:
                assert result['status']=='rate_limited' and saved()==original
                assert calls==[0,0,0,40]
                assert prepare_catalog_attempt(tmp_path,{}) is None
            else:
                assert calls==[0,0,0,40,0]
                published=saved()
                assert published['complete'] and set(published['ids'])=={str(i) for i in range(2,43)}
                assert published['sku_prices']['2']['price_rub']==129
                assert '1' not in published['sku_prices']
                with closing(sqlite3.connect(progress.path)) as db:
                    assert db.execute('SELECT started_at FROM lenta_category_archives WHERE pass_key=?',
                                      (original['key'],)).fetchall()==[(original['started_at'],)]
                    assert not db.execute('SELECT 1 FROM lenta_category_refreshes').fetchone()
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['moved','returned'])
async def test_lenta_verified_menu_reopens_an_existing_section_without_mixing_generations(tmp_path,monkeypatch,change):
    import json
    import sqlite3
    import time
    from contextlib import closing
    from datetime import datetime, timezone

    from grocery.background_maintenance import prepare_catalog_attempt
    from grocery.catalog_progress import CatalogProgress
    from grocery.engine import Engine
    from grocery.lenta import PICKUP_CHANNEL
    from tests.test_magnolia_category import category_api

    engine = Engine(tmp_path)
    calls = []
    roots = [{'id':25,'name':'Крупы','parentId':0,'level':1},
             {'id':26,'name':'Бакалея','parentId':0,'level':1}]
    section = {'id':28,'name':'Гречка','parentId':25,'level':2}
    menu = [*roots,section]
    products = [101,102]

    async def cached_json(url, **kwargs):
        return {'hubs':[HUB]} if url.endswith('/hub') else {'stores':[DIRECTORY]}

    async def read_json(url,params):
        assert params['stores']=='1515' and params['channel']=='locc'
        if url.endswith('/categories'):
            return {'categories':menu}
        assert params['categoryId']==28
        offset=params['offset']
        calls.append(offset)
        return {'total':len(products),'items':[{'id':i,'storeId':1515,'categoryId':menu[-1]['parentId'],
                'isWeight':False,'name':f'Гречка {i} 200 г','prices':{'price':12900}}
                for i in products[offset:offset+40]]}

    monkeypatch.setattr(engine.transport,'cached_json',cached_json)
    monkeypatch.setattr(engine.transport,'json',read_json)
    q=engine.catalog_queue
    progress=CatalogProgress(tmp_path)
    def saved():
        return progress.saved_pass('lenta','1515',PICKUP_CHANNEL,'раздел 28','28')

    try:
        async with category_api(engine) as api:
            async def submit(body,key):
                reply=(await api.post('/api/catalog-queue/continue',json=body,
                                       headers={'Idempotency-Key':'lenta-menu-change-'+key})).raise_for_status().json()
                while reply.get('status')=='running':
                    reply=(await api.get(f"/api/catalog-queue/jobs/{reply['job_id']}")).raise_for_status().json()
                return reply

            location=REQ.location.model_dump() | {'address':DIRECTORY['address']}
            plan={'store_id':'1515','location':location}
            old_stamp=time.time()-25*3600
            with monkeypatch.context() as earlier:
                earlier.setattr('grocery.catalog_queue.time',SimpleNamespace(time=lambda:old_stamp))
                earlier.setattr('grocery.lenta_catalog.now',lambda:datetime.fromtimestamp(old_stamp,timezone.utc).isoformat())
                first=await submit({'lenta_category':plan | {'category_id':28}},'old-window')
            key=first['queue_id']
            original=saved()
            assert original['ids']==['101','102'] and calls==[0]
            assert original['published_category']['parent_ids']==[25]

            menu=[*roots,section | {'parentId':26}] if change=='moved' else roots
            refusal=await submit({'queue_id':key,'expected_last_attempt':q.get(key)['last_attempt']},'old-menu')
            assert refusal['status']==('lenta_category_changed' if change=='moved' else 'lenta_category_not_in_menu')
            assert saved()==original and calls==[0]
            if change=='returned':
                pending=prepare_catalog_attempt(tmp_path,{})
                assert pending is None or pending['request']['queue_id']!=key
                menu=[*roots,section]
                await submit({'lenta_category':plan},'return-menu')

            products=list(range(200,241))
            stale=q.get(key)
            attempt=prepare_catalog_attempt(tmp_path,{})
            new_cursor=q.get(key)
            assert new_cursor['state']['next_offset']==0 and new_cursor['last_attempt']!=stale['last_attempt']
            assert new_cursor['state']['lenta_category']['parent_ids']==([26] if change=='moved' else [25])
            assert new_cursor['state']['lenta_refresh']['from_started_at']==original['started_at']
            # The scheduler replaced the original cursor atomically. An older
            # request cannot use its former offset against this menu.
            replay=await submit({'queue_id':key,'expected_last_attempt':stale['last_attempt']},'stale-cursor')
            assert replay['status']=='cursor_already_advanced' and calls==[0]
            if attempt['request']['queue_id']==key:
                opening=attempt['request']
            else:
                opening={'queue_id':key,'max_requests':6,'expected_last_attempt':new_cursor['last_attempt']}
            await submit(opening,'new-window')
            assert saved()==original and calls==[0,0]
            children=(await api.get('/api/catalog-progress?lenta_store_id=1515')).raise_for_status().json()
            assert children['passes'][0]['refresh_pending']['observed_skus']==40

            await submit({'queue_id':key,'max_requests':6,'expected_last_attempt':q.get(key)['last_attempt']},'new-tail')
            assert calls==[0,0,0,40,0]
            accepted=saved()
            assert accepted['complete'] and accepted['ids']==[str(i) for i in products]
            assert accepted['published_category']['parent_ids']==([26] if change=='moved' else [25])
            with closing(sqlite3.connect(progress.path)) as db:
                archived,=db.execute('SELECT snapshot FROM lenta_category_archives WHERE pass_key=?',
                                     (original['key'],)).fetchone()
                assert json.loads(archived)==original
            assert sum(row['id']==key for row in q.rows())==1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('fault','expected_status','requests','saved_count'),[
    (None,'lenta_batch_complete',6,3),
    ('budget','request_budget',5,2),
    ('denied','rate_limited',5,1),
    ('mixed_store','lenta_batch_scope_mismatch',0,0),
])
async def test_lenta_batches_first_windows_under_one_verified_store_menu(tmp_path,fault,expected_status,requests,saved_count):
    import json
    import sqlite3
    from contextlib import closing

    from grocery.background_maintenance import plan_lenta_batch, prepare_catalog_attempt
    from grocery.budget import BudgetClient
    from grocery.catalog_progress import CatalogProgress
    from grocery.engine import Engine
    from grocery.lenta import PICKUP_CHANNEL
    from tests.test_magnolia_category import category_api

    calls = []
    engine = Engine(tmp_path)
    categories = [dict(id=cid,parentId=0,level=1,name=title)
                  for cid,title in [(28,'Гречка'),(29,'Рис'),(30,'Перловка')]]

    def upstream(request):
        path = request.url.path
        if path=='/v1/stores':
            calls.append('directory')
            return httpx.Response(200,json={'stores':[DIRECTORY]})
        if path=='/v1/stores/nearest/hub':
            calls.append('hub')
            return httpx.Response(200,json={'hubs':[HUB]})
        assert request.url.params['stores']=='1515' and request.url.params['channel']=='locc'
        if path.endswith('/categories'):
            calls.append('menu')
            return httpx.Response(200,json={'categories':categories})
        assert path.endswith('/items') and request.url.params['offset']=='0'
        cid=int(request.url.params['categoryId']); calls.append(cid)
        if fault=='denied' and cid==29:
            return httpx.Response(429,headers={'Retry-After':'3600'})
        return httpx.Response(200,json={'total':1,'items':[{'id':100+cid,'storeId':1515,'categoryId':cid,
            'name':f'Крупа {cid} 200 г','isWeight':False,'prices':{'price':100*cid}}]})

    await engine.transport.http.aclose()
    engine.transport.http=BudgetClient(transport=httpx.MockTransport(upstream))
    try:
        async with category_api(engine) as api:
            async def submit(body,key):
                result=(await api.post('/api/catalog-queue/continue',json=body,
                                       headers={'Idempotency-Key':'lenta-batch-fixture-'+key})).raise_for_status().json()
                while result.get('status')=='running':
                    result=(await api.get(f"/api/catalog-queue/jobs/{result['job_id']}")).raise_for_status().json()
                return result

            location=REQ.location.model_dump() | {'address':DIRECTORY['address']}
            await submit({'lenta_category':{'store_id':'1515','location':location},'max_requests':3},'menu')
            engine.transport.cache.clear()
            calls.clear()
            state={}
            initial=prepare_catalog_attempt(tmp_path,state)
            capability=(await api.get('/api/shopping-capabilities')).raise_for_status()
            plan_lenta_batch(tmp_path,SimpleNamespace(get=lambda _:capability),state,initial)
            entries=initial['request']['lenta_batch']
            assert len(entries)==3 and initial['request']['max_requests']==6
            assert not calls
            queue=engine.catalog_queue
            if fault=='mixed_store':
                with closing(sqlite3.connect(queue.path)) as db,db:
                    key=entries[1]['queue_id']
                    row=queue.get(key); row['state']['store']['id']='1516'
                    db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(row),key))
            request=initial['request'] | {'max_requests':5 if fault=='budget' else 6}
            outcome=await submit(request,'workers')
            assert outcome['status']==expected_status and outcome['pages_read']==saved_count
            assert outcome['request_budget']['used']==requests
            assert calls==(['directory','hub','menu',28,29,30][:requests])
            progress=CatalogProgress(tmp_path)
            for i,cid in enumerate([28,29,30]):
                saved=progress.saved_pass('lenta','1515',PICKUP_CHANNEL,f'раздел {cid}',str(cid))
                if i<saved_count:
                    assert saved['complete'] and saved['ids']==[str(cid+100)]
                    assert saved['sku_prices'][str(cid+100)]['price_rub']==cid
                else:
                    assert saved is None
            if fault is None:
                duplicate=await submit(request,'retry-with-stale-positions')
                assert duplicate['request_budget']['used']==0
                assert [row['status'] for row in duplicate['category_results']]==['cursor_already_advanced']*3
            if fault=='denied':
                assert queue.source_retry_after('lenta')==outcome['retry_after']
    finally:
        await engine.transport.close()
