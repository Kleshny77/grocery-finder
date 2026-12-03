import json

import httpx
import pytest

from grocery.budget import BudgetClient, BudgetExceeded
from grocery.models import SearchRequest, Store, now
from grocery.palych import (BASE, SELECT, BAKERY_PATH, BAKERY_TITLE, EmptyPickupSelector, Palych,
                            PickupRead, ProductCards, parse_card, selector_identity, validate_context)


SHOP = Store(id='484', name='У Палыча', address='Москва, 9-я Парковая улица, 66к1',
             latitude=55.806817, longitude=37.799338, distance_m=2459)


def test_prices_require_exact_shop_and_pickup_mode_in_product_response():
    page = '''<a class="header-delivery__address-link on_popup" delivery="2">
      <span class="header-delivery__address-link-text">Москва, 9-я Парковая улица, 66к1</span></a>
      <div class="header-delivery__message">Предзаказ на завтра</div>'''
    assert validate_context(page, SHOP) == 'Предзаказ на завтра'
    with pytest.raises(ValueError):
        validate_context(page.replace('66к1', '66к2'), SHOP)
    with pytest.raises(ValueError):
        validate_context(page.replace('delivery="2"', 'delivery="1"'), SHOP)
    with pytest.raises(ValueError):
        selector_identity('<div data-shops-item="484" data-lat="55.1" data-lon="37.1" data-xml-id="wrong">', SHOP)


def test_preorder_price_is_not_stock_and_conflicting_or_hidden_prices_are_excluded():
    parser = ProductCards()
    parser.feed('''<div id="productId10"><div class="delivery-label">МАГАЗИН</div>
      <div class="products__item__price__normal">1 930 ₽</div>
      <a class="products__item__name" href="/catalog/torty/10/">Торт 840 г</a>
      <div class="to_cart" data-rel="10" rel="1930"><input max="6277"></div></div>''')
    row = parser.cards[0]
    offer = parse_card(row, SHOP, now(), 'Предзаказ на завтра')
    assert offer.sales_channel == 'palych_pickup_preorder'
    assert offer.stock is None and offer.availability == 'unknown'
    assert offer.price_rub == 1930 and offer.amount == 840
    assert offer.store_context_verified
    assert offer.price_condition == 'Предзаказ с получением в магазине. Предзаказ на завтра'
    assert parse_card(dict(row, button_price=2000), SHOP, now(), '') is None
    assert parse_card(dict(row, price='от 1930 ₽'), SHOP, now(), '') is None
    assert parse_card(dict(row, label='ДОСТАВКА'), SHOP, now(), '') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('same_sku', [True, False])
async def test_empty_pickup_selector_can_report_public_stock_without_prices(monkeypatch, same_sku):
    path = '/catalog/torty/36006/napoleon_tort_900_g/'
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path))
        if request.url.path == '/':
            return httpx.Response(200, text='')
        if request.url.path == SELECT:
            return httpx.Response(200, json={'layout':'<div class="select-shops"></div>'})
        if request.url.path == '/search/':
            return httpx.Response(200, text=f'<div id="productId36006"><a class="products__item__name" '
                f'href="{path}">Наполеон торт 900 г</a></div>')
        assert request.url.path == path
        product = json.dumps({'@type':'Product', 'name':'Наполеон торт 900 г',
                              'url':BASE + path if same_sku else BASE + path.replace('36006','3642'),
                              'offers':{'price':1299}})
        return httpx.Response(200, text=f'<script type="application/ld+json">{product}</script>'
            '<div class="product-shops-head__title">В наличии в 1 магазине</div>'
            '<ul class="product-shops-list scroll">'
            '<div class="product-shops-item__text">Москва, 9-я Парковая улица, 66к1</div></ul>'
            '<div class="product-shops-item__text">Москва, 9-я Парковая улица, 66к2</div>')

    async def stores(_):
        return [SHOP, SHOP.model_copy(update={'id':'485','address':SHOP.address.replace('66к1','66к2')})]

    provider = Palych(None)
    monkeypatch.setattr(provider, 'local_stores', stores)
    monkeypatch.setattr('grocery.palych.BudgetClient',
                        lambda **kw: BudgetClient(**kw, transport=httpx.MockTransport(respond)))
    result = await provider.search(SearchRequest(query='Наполеон'))
    assert result.error_code == 'pickup_selector_empty' and result.status == 'error'
    assert result.offers == []
    assert {branch['state'] for branch in result.browser_evidence['branches']} == {'unavailable'}
    items = result.browser_evidence['public_stock']['items']
    if same_sku:
        assert len(items) == 1 and items[0]['product_id'] == '36006'
        assert items[0]['matched_store_ids'] == [SHOP.id]
        assert 'price' not in items[0] and 'quantity' not in items[0]
    else:
        assert items == []
    assert seen.count(('GET','/search/')) == 1 and seen.count(('GET',path)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('fault,stop_reason', [
    (None,None), ('delivery_label',None), ('budget','request_budget'), ('redirect','page_unavailable'),
    ('wrong_store','category_context_unverified'), ('overlap','overlapping_pages'),
    ('different_next_filter','pagination_unverified'),
])
async def test_bakery_preorder_scope_in_normal_api(tmp_path, monkeypatch, fault, stop_reason):
    from fastapi import FastAPI
    from grocery.catalog_progress import CatalogProgress
    from grocery.engine import Engine
    from grocery.purchase_mode import purchase_mode_issue

    requests = []

    def card(sku):
        label = 'ДОСТАВКА' if sku == 13 and fault == 'delivery_label' else 'МАГАЗИН'
        return (f'<div id="productId{sku}"><div class="delivery-label">{label}</div>'
                '<div class="products__item__price__normal">120 ₽</div>'
                f'<a class="products__item__name" href="/catalog/3pie-01/{sku}/pirog/">Пирог с сыром 200 г</a>'
                f'<div class="to_cart" data-rel="{sku}" rel="120"></div></div>')

    def respond(request):
        assert request.url.host == 'msk.palich.ru'
        if request.url.path == '/shops/':
            return httpx.Response(200, text='var shops = '+json.dumps([
                {'id':SHOP.id,'address':SHOP.address,'location':[SHOP.latitude,SHOP.longitude]},
            ]))
        if request.url.path == '/':
            return httpx.Response(200, text='')
        if request.url.path == SELECT:
            return httpx.Response(200, json={'layout':
                f'<div data-shops-item="{SHOP.id}" data-lat="{SHOP.latitude}" data-lon="{SHOP.longitude}"'
                ' data-xml-id="test-shop">Селектор</div>'})
        assert request.url.path == BAKERY_PATH
        page = int(request.url.params.get('PAGEN_1','1'))
        requests.append(page)
        if fault == 'budget' and page == 2:
            raise BudgetExceeded
        if fault == 'redirect' and page == 2:
            return httpx.Response(302, headers={'Location':'https://example.net/'})
        address = SHOP.address.replace('66к1','66к2') if fault == 'wrong_store' and page == 2 else SHOP.address
        next_url = BAKERY_PATH+'?PAGEN_1=2'
        if fault == 'different_next_filter':
            next_url += '&amp;sort=price'
        navigation = f'<span class="catalog-pagination__link catalog-pagination__link--active">{page}</span>'
        if page == 1:
            navigation += (f'<button class="button button__plus" data-show-more="{next_url}">Показать еще</button>'
                           f'<a class="catalog-pagination__link" href="{BAKERY_PATH}?PAGEN_1=2">2</a>')
        else:
            navigation += f'<a class="catalog-pagination__link" href="{BAKERY_PATH}?PAGEN_1=1">1</a>'
        ids = range(1,13) if page == 1 else [12 if fault == 'overlap' else 13]
        return httpx.Response(200, text=
            '<a class="header-delivery__address-link" delivery="2">'
            f'<span class="header-delivery__address-link-text">{address}</span></a>'
            '<div class="header-delivery__message">Получение завтра. Оплата отдельно</div>'
            f'<h1>{BAKERY_TITLE}</h1>'+''.join(map(card,ids))+navigation)

    monkeypatch.setattr('grocery.palych.BudgetClient',
                        lambda **kw: BudgetClient(**kw, transport=httpx.MockTransport(respond)))
    engine = Engine(tmp_path)
    app = FastAPI()
    app.post('/api/search')(engine.search)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as api:
            response = await api.post('/api/search',json={'query':'выпечка','sources':['u_palycha'],
               'per_source_limit':10,'location':{'latitude':SHOP.latitude,'longitude':SHOP.longitude,'radius_m':100}})
        result = response.json()
        source = next(row for row in result['sources'] if row['id']=='u_palycha')
        branch, = source['browser_evidence']['branches']
        window = branch['category_window']
        assert requests == ([1] if fault=='different_next_filter' else [1,2])
        seen = 12 if stop_reason else 13
        prices = seen - (1 if fault == 'delivery_label' else 0)
        assert window['stop_reason']==stop_reason and not window['full_assortment_verified']
        assert window['pages_read'] == (1 if stop_reason else 2)
        assert window['unique_candidate_skus'] == seen and window['priced_skus'] == prices
        assert window['unresolved_price_reasons'] == ({'pickup_label_unconfirmed':1} if fault == 'delivery_label' else {})
        assert window['end_marker_seen'] == (stop_reason is None)
        offer = result['groups']['nearby_catalog'][0]
        assert offer['store_context_verified'] and offer['stock'] is None
        assert offer['price_condition'] == 'Предзаказ с получением в магазине. Получение завтра'
        assert purchase_mode_issue(offer,'in_store') == 'in_store_price_required'
        assert purchase_mode_issue(offer,'store_or_pickup') is None
        proof, = CatalogProgress(tmp_path).rows()
        assert not proof['complete'] and proof['total'] is None and proof['scope']=='pickup_preorder_category'
        assert proof['sku_price_observations']['with_saved_price_evidence'] == window['priced_skus']
        last = engine.coverage_journal.data['branches']['u_palycha:'+SHOP.id]
        assert last['last_price_example']['price_scope'] == 'online_pickup'
        assert last['last_catalog_read']['price_scope'] == 'online_pickup'
        assert 'branch_catalog' not in last['last_prices_by_scope']
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_public_stock_fills_only_empty_pickup_selectors_in_a_mixed_search(monkeypatch):
    missing = SHOP.model_copy(update={'id':'485','address':'Москва, Тестовая улица, 4'})
    provider = Palych(None)

    async def stores(_):
        return [SHOP, missing]

    async def read(_req, store):
        if store.id == missing.id:
            raise EmptyPickupSelector
        return PickupRead([], False)

    async def stock(_req, scope, observations):
        assert scope == [missing]
        observations.append({'product_id':'50','matched_store_ids':[missing.id]})

    monkeypatch.setattr(provider,'local_stores',stores)
    monkeypatch.setattr(provider,'read_store',read)
    monkeypatch.setattr(provider,'read_public_stock',stock)
    result = await provider.search(SearchRequest(query='хлеб'))
    assert result.status == 'partial'
    assert not result.offers and not result.catalog_price_evidence
    assert result.browser_evidence['public_stock']['items'][0]['matched_store_ids'] == [missing.id]
