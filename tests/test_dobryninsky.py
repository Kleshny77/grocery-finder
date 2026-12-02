import json
from pathlib import Path

import pytest

from grocery.dobryninsky import literal, native_shops, product_offers, validate_context, NextPage
from grocery.models import SearchRequest, Store, now


def store():
    return Store(id='28', name='Добрынинский', address='Большая Черкизовская улица, 5, корп. 1',
                 latitude=55.797405, longitude=37.720681)


def test_selected_branch_requires_actual_zone_address_coordinates_and_mode():
    s = store()
    state = {'ZONE': '28', 'ADDRESS': s.address, 'TYPE': 'pickup', 'COORDS': [s.longitude, s.latitude]}
    def page(value): return 'selected: ' + json.dumps(value) + ', stores: []'
    validate_context(page(state), s)
    for change in ({'ZONE': '60'}, {'TYPE': 'delivery'}, {'ADDRESS': 'Другой дом, 1'}, {'COORDS': [37.7, 55.7]}):
        with pytest.raises(ValueError): validate_context(page({**state, **change}), s)
    with pytest.raises(ValueError): validate_context('selected: "", stores: []', s)
    with pytest.raises(ValueError): literal("{'x': __import__('os').system('whoami')}")
    assert literal("{'selected':false,'value':null,'ok':true}") == {'selected': False, 'value': None, 'ok': True}


def test_directory_filters_radius_and_retains_native_id():
    raw = [{'id': '28', 'address': store().address, 'coords': ['55.797405', '37.720681']},
           {'id': '999', 'address': 'Другой город', 'coords': ['56.1', '37.1']}]
    found = native_shops('shops: ' + repr(raw) + ', smallMap: "map"', SearchRequest(query='молоко'))
    assert [s.id for s in found] == ['28']
    assert found[0].distance_m <= 3000


def test_price_uses_selected_sku_measure_and_explicit_discount_not_html_digits():
    item = json.loads(Path(__file__).with_name('fixtures').joinpath('dobryninsky-item.json').read_text())
    sku = item['OFFERS'][0]
    price = sku['ITEM_PRICES'][0]
    price['BASE_PRICE'] = '299.99'
    def parse(): return product_offers('new JCCatalogItem(' + json.dumps(item) + ');', store(), now())
    offer, = parse()
    assert (offer.price_rub, offer.regular_price_rub, offer.unit_price_unit) == (219.99, 299.99, 'liter')
    assert offer.stock is None and offer.availability == 'unknown'
    assert offer.sales_channel == 'dobryninsky_online_pickup'
    assert offer.store_context_verified and offer.url.startswith('https://dobryninski.ru/catalog/')
    sku['ITEM_MEASURE_RATIOS'] = [{'RATIO': '1'}]; sku['ITEM_MEASURE_RATIO_SELECTED'] = '0'
    assert len(parse()) == 1
    price['RATIO_PRICE'] = '1'
    assert parse() == []
    price['RATIO_PRICE'] = '219.99'
    sku['MEASURE'] = 'unknown'
    assert parse() == []
    sku['MEASURE'] = 'шт'; price['MIN_QUANTITY'] = '2'
    assert parse() == []


def test_pagination_uses_explicit_next_link():
    parser = NextPage()
    parser.feed('<li class="bx-pag-next"><a href="/catalog/search.php?q=milk&amp;PAGEN_1=2">Next</a></li>')
    assert parser.next == '/catalog/search.php?q=milk&PAGEN_1=2'
