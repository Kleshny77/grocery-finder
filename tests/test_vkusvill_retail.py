import json
from types import SimpleNamespace

import httpx
import pytest

from grocery.models import Offer, SearchRequest, Store
from grocery.vkusvill_retail import POLICY, MINI_FILTER, mini_ids, native_product, policy_products, retail_offers, reviewed_store_location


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
        offers, proof = await retail_offers(http, SearchRequest(query='молоко'), [candidate], stores)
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
    req=SearchRequest(query='молоко')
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
