import pytest

from grocery.models import Store, now
from grocery.palych import ProductCards, parse_card, selector_identity, validate_context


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
