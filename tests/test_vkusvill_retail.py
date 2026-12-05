import json
from types import SimpleNamespace

import httpx
import pytest

from grocery.models import Offer, SearchRequest, Store
from tests.retail_requests import retail_search_request
from grocery.vkusvill_retail import (POLICY, STOCK_MAP, MINI_FILTER, mini_ids, native_product, policy_products,
                                    retail_offers, reviewed_store_location)


POLICY_HTML = '''<p>Мы сохраняем единые цены для онлайна и офлайна на «Базовую корзину»
для Москвы и Московской области. <a href="/goods/moloko-173.html">Молоко</a>.
Цена будет одинаковой и в розничных магазинах, и в интернет-каталоге.</p>
<footer><a href="/goods/other-999.html">Рекомендация</a></footer>'''


def product_html(sku='173', region='55.753215,37.622504'):
    data = {'@type': 'Product', 'sku': sku, 'url': f'https://vkusvill.ru/goods/moloko-{sku}.html',
            'offers': {'price': 93, 'priceCurrency': 'RUB'}}
    return f'<script>var regionCoords=[{region}];</script><script type="application/ld+json">{json.dumps(data)}</script>'


def test_policy_requires_current_explicit_rule_and_only_its_exact_product_links():
    assert set(policy_products(POLICY_HTML)) == {'173'}
    assert policy_products(POLICY_HTML.replace('единые цены', 'разные цены')) == {}
    assert policy_products(POLICY_HTML.replace('для Москвы', 'для Казани')) == {}


def test_product_price_rejects_wrong_region_sku_currency_and_promotion():
    assert native_product(product_html(), '173')[1] == 93
    for page in [product_html('174'), product_html(region='59.93,30.33'),
                 product_html().replace('RUB', 'USD'), product_html() + '<span class="Price--old">150</span>']:
        with pytest.raises(ValueError):
            native_product(page, '173')


def test_mini_filter_must_be_applied_not_just_present():
    page = f'<input id="{MINI_FILTER}" checked> <script>shopListItems={{"mini":{{"ID":"mini"}}}};</script>'
    assert mini_ids(page) == {'mini'}
    with pytest.raises(ValueError):
        mini_ids(page.replace(' checked', ''))


@pytest.mark.asyncio
async def test_branch_prices_require_fresh_stock_identity_exclude_mini_and_keep_generic_input():
    mini = f'<input id="{MINI_FILTER}" checked> <script>shopListItems={{"mini":{{"ID":"mini"}}}};</script>'
    rows = [dict(id=code, geometry={'coordinates': coords}, properties={'shopRest': '7 шт'})
            for code, coords in [('home', [55.80835,37.76008]), ('mini', [55.80835,37.76008]),
                                 ('moved', [56.0,38.0]), ('unknown', [55.80835,37.76008])]]
    requests = []
    async def handle(req):
        requests.append(req)
        if str(req.url) == POLICY:return httpx.Response(200, text=POLICY_HTML)
        if req.url.path == '/shops/':return httpx.Response(200, text=mini)
        if req.url.path.startswith('/goods/'):return httpx.Response(200, text=product_html())
        assert req.headers.get('x-requested-with') == 'XMLHttpRequest'
        assert req.url.params['id'] == '173'
        return httpx.Response(200, json={'shop_points_features': rows})
    stores = [Store(id=s, name='ВкусВилл', address='г. Москва, Амурская, 1А к3',
                    latitude=55.80835, longitude=37.76008, distance_m=1) for s in ['home','mini','moved']]
    candidate = Offer(id='173', source='vkusvill', name='Молоко 1 л', price_rub=999, amount=1000, amount_unit='ml')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        offers, proof = await retail_offers(http, retail_search_request(query='молоко'), [candidate], stores)
    assert len(offers) == 1 and offers[0].store.id == 'home'
    assert offers[0].price_rub == 93 and offers[0].unit_price == 93
    assert offers[0].store_context_verified and offers[0].price_context_method
    assert offers[0].sales_channel == 'vkusvill_base_basket'
    assert offers[0].regular_price_rub is None and not offers[0].requires_loyalty
    assert candidate.price_rub == 999 and not candidate.store_context_verified
    assert proof['excluded_mini_stores'] == ['mini']
    assert len(requests) == 4


@pytest.mark.asyncio
async def test_reviewed_storefront_uses_native_stock_identity_without_extending_user_radius():
    req=SearchRequest(query='молоко', location={'latitude':55.81107, 'longitude':37.73902, 'radius_m':3000})
    native=Store(id='28028',name='ВкусВилл',address='г. Москва, ул. Фортунатовская, д. 33/44',
                 latitude=55.78377,longitude=37.73902,distance_m=3034)
    corrected=reviewed_store_location(native,req)
    assert corrected.distance_m < 3000 < native.distance_m
    for change in [{'id':'28029'},{'address':'Фортунатовская, 34/44'},{'latitude':55.7836}]:
        changed=native.model_copy(update=change)
        assert reviewed_store_location(changed,req)==changed
    candidate=Offer(id='173',source='vkusvill',name='Молоко 1 л',price_rub=999,amount=1000,amount_unit='ml')
    mini=f'<input id="{MINI_FILTER}" checked><script>shopListItems={{"mini":{{"ID":"mini"}}}};</script>'
    for moved in [False,True]:
        async def handle(request):
            if str(request.url)==POLICY:return httpx.Response(200,text=POLICY_HTML)
            if request.url.path=='/shops/':return httpx.Response(200,text=mini)
            if request.url.path.startswith('/goods/'):return httpx.Response(200,text=product_html())
            assert 3000 < int(request.url.params['distance']) < 3100
            return httpx.Response(200,json={'shop_points_features':[
                dict(id='28028',geometry={'coordinates':[55.7836 if moved else 55.78377,37.73902]},properties={'shopRest':'12 шт'}),
                dict(id='outside',geometry={'coordinates':[55.78377,37.73902]},properties={'shopRest':'12 шт'})]})
        outside=native.model_copy(update={'id':'outside'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            offers,_=await retail_offers(http,req,[candidate],[corrected,outside])
        assert len(offers)==(0 if moved else 1)
        if offers:
            assert offers[0].store.id=='28028' and offers[0].price_rub==93
            assert offers[0].store.distance_m < 3000 and offers[0].stock==12
            assert any('5080102582' in url for url in offers[0].evidence_urls)


@pytest.mark.asyncio
@pytest.mark.parametrize('label,availability', [('3,5 кг','confirmed'), ('По запросу','unknown')])
async def test_policy_price_keeps_weight_or_unknown_quantity_out_of_package_stock(label, availability):
    async def handle(req):
        if str(req.url) == POLICY:
            return httpx.Response(200, text=POLICY_HTML)
        if req.url.path == '/shops/':
            return httpx.Response(200, text=f'<input id="{MINI_FILTER}" checked>'
                '<script>shopListItems={"mini":{"ID":"mini"}};</script>')
        if req.url.path.startswith('/goods/'):
            return httpx.Response(200, text=product_html())
        return httpx.Response(200, json={'shop_points_features':[
            {'id':'local', 'geometry':{'coordinates':[55.8,37.75]}, 'properties':{'shopRest':label}},
        ]})

    req = SearchRequest(query='артикул 173', location={'latitude':55.8,'longitude':37.75,'radius_m':500})
    store = Store(id='local', name='ВкусВилл', address='Москва, Тестовая улица, 4',
                  latitude=55.8, longitude=37.75, distance_m=0)
    sample = Offer(id='173', source='vkusvill', name='Молоко 1 л', price_rub=90, amount=1000, amount_unit='ml')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        offers, _ = await retail_offers(http, req, [sample], [store])
    offer, = offers
    assert offer.store_context_verified and offer.price_rub == 93
    assert offer.availability == availability and offer.stock is None
    assert bool(offer.stock_observed_at) == (availability == 'confirmed')


@pytest.mark.asyncio
@pytest.mark.parametrize('state,quantity,unit', [
    ('available',1,'piece'), ('available',2.4,'kg'), ('unavailable',0,'piece'),
    ('empty',None,None), ('no_store_readback',None,None), ('other_store',None,None), ('conflict',None,None),
    ('moved',None,None), ('rate_limited',None,None), ('wrong_card_sku',None,None),
    ('without_price',1,'piece'),
])
async def test_exact_stock_api_does_not_promote_catalog_price_to_branch(tmp_path, state, quantity, unit):
    from fastapi import FastAPI
    from grocery.engine import Engine

    postal = 'Тестовая улица, 4'
    coords = [55.8,37.75]
    shops = {'1':{'ID':'101','ADDRESS':postal,'CITY':'Москва','LAT':coords[0],'LON':coords[1]},
             '2':{'ID':'102','ADDRESS':'Тестовая улица, 8','CITY':'Москва','LAT':55.801,'LON':37.75}}
    stock_requests = []

    async def handle(req):
        if req.url.host == 'mcp.vkusvill.ru':
            data = {'id':127332,'name':'Сырники 120 г','unit':'шт','weight':{'value':120,'unit':'г'},
                    'url':'https://vkusvill.ru/goods/syrniki-127332.html',
                    'properties':[{'name':'Состав','value':'Творог, сахар'},
                                  {'name':'Пищевая ценность в 100 г','value':'Белки 10 г; 180 ккал'}]}
            if state != 'without_price':
                data['price'] = {'current':150}
            return httpx.Response(200, json={'result':{'structuredContent':{'data':data}}})
        if req.url.path == '/shops/':
            return httpx.Response(200, text='shopListItems = '+json.dumps(shops))
        if req.url.path.startswith('/goods/'):
            return httpx.Response(200, text=product_html('127333' if state == 'wrong_card_sku' else '127332'))
        assert req.url.path == httpx.URL(STOCK_MAP).path
        assert req.url.params['id'] == '127332'
        stock_requests.append(req.url.path)
        if state == 'rate_limited':
            return httpx.Response(429)
        if state == 'no_store_readback':
            return httpx.Response(200, json={'shop_points_features':None})
        label = '2,4 кг' if unit == 'kg' else '0 шт' if quantity == 0 else '1 шт'
        row = dict(id='105' if state == 'other_store' else '101',
                   geometry={'coordinates':[55.82,37.75] if state == 'moved' else coords},
                   properties={'shopRest':label})
        points = [] if state == 'empty' else [row]
        if state == 'conflict':
            points.append(dict(row, properties={'shopRest':'4 шт'}))
        return httpx.Response(200, json={'shop_points_features':points})

    engine = Engine(tmp_path)
    await engine.transport.http.aclose()
    engine.transport.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    app = FastAPI()
    app.post('/api/search')(engine.search)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as api:
            response = await api.post('/api/search',json={'query':'артикул 127332','sources':['vkusvill'],
                 'location':{'latitude':coords[0],'longitude':coords[1],'radius_m':500}})
        result = response.json()
        source = next(row for row in result['sources'] if row['id'] == 'vkusvill')
        stock = source['browser_evidence']['public_stock']
        assert stock['catalog_product_id'] == '127332' and stock['store_count'] == 2
        assert not stock['price_verified'] and not stock['full_assortment_verified'] and not stock['physical_stock_verified']
        assert stock['status'] == {
            'rate_limited':'rate_limited','wrong_card_sku':'read_failed','no_store_readback':'no_store_readback',
        }.get(state,'read')
        if state == 'rate_limited':
            assert stock['failed_stage'] == 'stock_map' and stock['http_status'] == 429
        if state == 'wrong_card_sku':
            assert stock['failed_stage'] == 'product_card'
        assert bool(stock_requests) == (state != 'wrong_card_sku')
        if quantity is None:
            assert stock['unknown_store_count'] == 2 and not stock['items']
        else:
            record, = stock['items']
            assert record['store']['id'] == '101' and record['catalog_product_id'] == '127332'
            assert stock['confirmed_store_count'] == stock['unknown_store_count'] == 1
            assert record['state'] == ('available' if quantity else 'unavailable')
            assert record['quantity'] == quantity and record['quantity_unit'] == unit
            assert record['observed_at'] and 'price_rub' not in record
        assert not result['groups']['nearby_catalog']
        assert not engine.coverage_journal.data['branches']
        with engine.price_history.connect() as db:
            assert db.execute('SELECT count(*) FROM prices').fetchone()[0] == 0
        if state == 'without_price':
            assert not result['groups']['catalog_only']
        else:
            offer, = result['groups']['catalog_only']
            assert offer['price_rub'] == 150 and offer['store'] is None and offer['stock'] is None
            assert offer['ingredients'] == 'Творог, сахар' and offer['nutrition']['basis'] == '100g'
            assert offer['amount'] == 120
    finally:
        await engine.transport.close()
