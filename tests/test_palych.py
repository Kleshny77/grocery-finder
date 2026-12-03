import json

import httpx
import pytest

from grocery.budget import BudgetClient
from grocery.models import SearchRequest, Store, now
from grocery.palych import BASE, SELECT, Palych, ProductCards, parse_card, selector_identity, validate_context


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
