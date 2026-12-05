import json

import pytest

from grocery.dixy_detail_fields import dixy_public_fields


ARTICLE = '2000154321'
PRODUCT_ID = '91054'
TITLE = 'Творог Тестовый, 5%, 450 г'
STAMP = '2026-12-04T00:20:00+00:00'
FRONT = '/upload/iblock/test/package-front.webp'
BACK = '/upload/iblock/test/package-back.webp'
THIRD = '/upload/iblock/test/package-side.webp'
METADATA = '<meta property="og:image" content="https://dixy.ru/upload/iblock/test/unrelated.webp">'


def nutrition_block(heading='Пищевая ценность в 100 г', *, fat='0 г'):
    nutrients = [('121', 'Калории'), ('16 г', 'Белки'), (fat, 'Жиры'), ('3 г', 'Углеводы')]
    rows = ''.join(f'<div class="block__wrap"><span class="block__title">{value}</span>'
                   f'<p class="text">{label}</p></div>' for value, label in nutrients)
    return (f'<div class="detail-data__holder"><span class="title">{heading}</span>'
            f'<div class="block">{rows}</div></div>')


def card(**overrides):
    product = {'id': int(PRODUCT_ID), 'xml_id': ARTICLE, 'url': f'/product/tvorog-test-{ARTICLE}/', 'title': TITLE,
               'src': FRONT, 'previews': [{'src': FRONT}, {'src': BACK}, {'src': THIRD}],
               'renderedProps': nutrition_block(), 'price': 121, 'balanceState': 'many'}
    product.update(overrides)
    return METADATA + f'<script>module.initElementData({json.dumps(product, ensure_ascii=False)});</script>'


def read(text):
    return dixy_public_fields(text, article=ARTICLE, product_id=PRODUCT_ID, title=TITLE, observed_at=STAMP)


@pytest.mark.parametrize(('heading', 'basis', 'duplicate'), [
    ('Пищевая ценность в 100 г', '100g', False),
    ('Пищевая ценность в 100 г', '100g', True),
    ('Пищевая ценность в 100 мл', '100ml', False),
], ids=['100g', 'identical-rendered-duplicates', '100ml'])
def test_dixy_public_fields_ties_explicit_label_and_photos_to_exact_variant(heading, basis, duplicate):
    block = nutrition_block(heading)
    result = read(card(renderedProps=block * (2 if duplicate else 1)))
    assert result['status'] == 'verified' and result['exact_name'] == TITLE and result['observed_at'] == STAMP
    assert result['nutrition'] == {'basis': basis, 'kcal': 121, 'protein': 16, 'fat': 0, 'carbs': 3}
    assert result['photo_candidates'] == [f'https://dixy.ru{FRONT}', f'https://dixy.ru{BACK}']
    assert not {'price', 'price_rub', 'stock', 'availability', 'balanceState'} & result.keys()


@pytest.mark.parametrize('rendered', [
    nutrition_block('Пищевая ценность'),
    nutrition_block() + nutrition_block(fat='1 г'),
    nutrition_block() + nutrition_block('Пищевая ценность в 100 мл'),
], ids=['missing-basis', 'conflicting-value', 'conflicting-basis'])
def test_dixy_public_fields_never_combines_conflicting_or_unscoped_labels(rendered):
    result = read(card(renderedProps=rendered))
    assert result['status'] == 'verified' and result['exact_name'] == TITLE
    assert result['nutrition'] is None


@pytest.mark.parametrize('changes', [
    {'xml_id': '2000154322'},
    {'id': 91055},
    {'url': '/product/tvorog-test-2000154322/'},
    {'url': 'https://other.example/product/tvorog-test-2000154321/'},
    {'title': 'Творог Тестовый, 5%, 400 г'},
], ids=['foreign-article', 'foreign-cms-id', 'foreign-product-link', 'foreign-origin', 'wrong-package'])
def test_dixy_public_fields_rejects_another_product_or_package(changes):
    result = read(card(**changes))
    assert result['status'] == 'variant_unverified'
    assert not result.get('exact_name') and result.get('nutrition') is None and not result.get('photo_candidates')


def test_dixy_public_fields_does_not_use_placeholder_or_detached_metadata_photos():
    result = read(card(src='/local/templates/dixy/no-photo.svg', previews=[
        {'src': 'https://other.example/upload/iblock/test/other.webp'},
        {'src': '/upload/iblock/test/placeholder.svg'},
    ]))
    assert result['status'] == 'verified' and result['photo_candidates'] == []
    missing_product = read(METADATA)
    assert missing_product['status'] == 'variant_unverified' and not missing_product.get('photo_candidates')


def test_dixy_catalog_keeps_exact_inline_label_and_its_own_scope():
    from grocery.dixy import Dixy, addressed_card_observations
    from grocery.models import SearchRequest, Store
    from grocery.ranking import rank

    store = Store(id='12', name='Дикси', address='Москва, Тестовая, 12', distance_m=15)
    result = {'id': PRODUCT_ID, 'xml_id': ARTICLE, 'url': f'/product/tvorog-test-{ARTICLE}/', 'title': TITLE,
              'priceSimple': 119, 'store': {'storeAddress': store.address}, 'canBuy': True, 'stock_quantity': 99,
              '_observed_at': STAMP, '_evidence': 'https://dixy.ru/', 'renderedProps': nutrition_block(),
              'src': '/upload/iblock/test/placeholder.svg', 'previews': {'src': FRONT}}
    req = SearchRequest(query='творог')
    matched, mismatched = [Dixy.parse_offers(store, req, [row])[0][0]
                           for row in (result, {**result, 'xml_id': '2000154322'})]
    assert matched.nutrition.basis == '100g' and matched.nutrition.protein == 16
    assert matched.metrics['nutrition_observation'] == {
        'scope': 'general_product_detail', 'observed_at': STAMP, 'cache_hit': False,
        'source_url': f'https://dixy.ru/product/tvorog-test-{ARTICLE}/',
    }
    assert matched.metrics['product_photo']['images'] == [f'https://dixy.ru{FRONT}']
    assert matched.stock is None and matched.availability == 'unknown'
    assert mismatched.nutrition.basis == 'unknown' and 'nutrition_observation' not in mismatched.metrics

    weighted = {**result, '_network_article':ARTICLE, 'hidePrice':True, 'realSymbol':'кг'}
    assert Dixy.parse_offers(store, req, [weighted])[0] == []
    saved = addressed_card_observations(store, [weighted])[ARTICLE]
    assert saved['nutrition'] == {'basis':'100g','kcal':121,'protein':16,'fat':0,'carbs':3}
    assert saved['photo_candidates'] == [f'https://dixy.ru{FRONT}']
    assert not addressed_card_observations(store, [{**weighted, 'xml_id':'2000154322'}])

    item, = rank([matched], req)['groups']['nearby_catalog']
    assert item.metrics['nutrition_observation']['scope'] == 'general_product_detail'
    assert item.metrics['product_photo']['images'] == [f'https://dixy.ru{FRONT}']


def test_dixy_public_fields_normalizes_article_alias_in_official_product_url():
    result = dixy_public_fields(card(xml_id='ЦТ0047040', url='/product/tvorog-test-tst0047040/'),
                                article='ЦТ0047040', product_id=PRODUCT_ID, title=TITLE, observed_at=STAMP)
    assert result['status'] == 'verified' and result['nutrition']['protein'] == 16


def test_dixy_preserves_published_ranges_without_using_them_as_scalar_values():
    block = nutrition_block(fat='3,4–4,5 г').replace('>121<', '>61-84 ккал<')
    label = read(card(renderedProps=block * 2))['nutrition']
    assert label == {'basis':'100g','protein':16,'carbs':3,
                     'ranges':{'kcal':[61,84],'fat':[3.4,4.5]}}
    assert read(card(renderedProps=block + block.replace('61-84','61-74')))['nutrition'] is None
    assert 'fat' not in read(card(renderedProps=nutrition_block(fat='4,5–3,4 г')))['nutrition']
