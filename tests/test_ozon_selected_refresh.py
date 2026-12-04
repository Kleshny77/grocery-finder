from types import SimpleNamespace

import pytest

from grocery.models import DeliveryQuote, Offer, QuantityPromotion, SearchRequest, Store
from grocery.normalize import finalize_offer
from grocery.product_media import saved_photo
from grocery.ranking import access_group
from grocery.selected_refresh import OzonSelected, context_equal, same_variant


ADDRESS = 'Тестовая ул., 11 к. 3'
SKU = '688374530'
STAMP = '2026-11-13T10:00:00+00:00'


def saved_offer():
    return finalize_offer(Offer(
        id=SKU, source='ozon_fresh', catalog_product_id=SKU,
        name='Напиток Cola 1 л', price_rub=90, regular_price_rub=120,
        bank_price_rub=85, bank_price_condition='Прежнее условие карты',
        price_condition='Прежняя акция', price_valid_until=STAMP,
        price_audience='personal', price_is_reference_only=True,
        quantity_promotion=QuantityPromotion(price_rub=80, minimum_quantity=2, condition='От двух'),
        applied_min_quantity=2, single_price_rub=95, single_requires_loyalty=True,
        catalog_context_verified=True, catalog_verified_address=ADDRESS,
        fulfillment='delivery', availability='confirmed', stock=7,
        stock_observed_at=STAMP, stock_evidence='old_warehouse_stock',
        delivery_address_verified=True, delivery_verified_address=ADDRESS,
        delivery_fee_rub=49, minimum_order_rub=500,
        delivery_quote=DeliveryQuote(eta_text='Прежний слот', courier_fee_rub=49, quoted_at=STAMP),
        observed_at=STAMP, cache_hit=True, metrics={'warehouse_id': 'old-hub'},
        evidence_urls=['https://www.ozon.ru/old-evidence/'],
        warnings=['Прежние условия доставки'],
    ))


def product(price_state):
    return {'pageInfo': {'url': f'/product/{SKU}/?miniapp=supermarket'}, 'widgetStates': {
        'addressBookBarWeb-1': {'customCell': {'cells': [
            {'type': 'text', 'text': {'text': ADDRESS}}]}},
        'webDetailSKU-1': {'isFresh': True, 'text': 'Артикул: '+SKU},
        'webProductHeading-1': {'title': 'Напиток Cola 1 л'},
        'webPrice-1': price_state,
        'webNutritionInfo-1': {'valuesSubtitle': 'На 100 г',
            'values': [{'label': 'ккал', 'value': '42'}]},
    }}


@pytest.mark.asyncio
@pytest.mark.parametrize('price_state,price,bank,loyalty,availability', [
    ({'price': '79 ₽', 'cardPrice': '77 ₽', 'isAvailable': True}, 79, 77, False, 'unknown'),
    ({'price': '79 ₽'}, 79, None, False, 'unknown'),
    ({'price': '79 ₽', 'isAvailable': False}, 79, None, False, 'unavailable'),
    ({'cardPrice': '77 ₽'}, 77, 77, True, 'unknown'),
])
async def test_selected_card_keeps_only_current_price_and_catalog_evidence(
        price_state, price, bank, loyalty, availability):
    old = saved_offer()
    before = old.model_dump()
    reader = OzonSelected(SimpleNamespace())
    paths = []

    async def page(path):
        paths.append(path)
        return product(price_state)

    reader.page = page
    current, = await reader.read_catalog([old])
    assert paths == [f'/product/{SKU}/?miniapp=supermarket']
    assert current.price_rub == price and current.bank_price_rub == bank
    assert current.bank_price_condition == ('Оплата картой Ozon Банка' if bank else None)
    assert current.requires_loyalty is loyalty and current.regular_price_rub is None
    assert not current.price_is_reference_only and current.price_audience == 'public'
    assert current.price_condition is current.price_valid_until is None
    assert current.quantity_promotion is current.applied_min_quantity is None
    assert current.single_price_rub is current.single_requires_loyalty is None
    assert current.stock is current.stock_observed_at is current.stock_evidence is None
    assert current.availability == availability
    assert current.store is None and not current.store_context_verified
    assert current.price_context_method is None and current.metrics == {}
    assert current.fulfillment == 'delivery_candidate' and not current.delivery_address_verified
    assert current.delivery_verified_address is current.delivery_fee_rub is None
    assert current.minimum_order_rub is current.delivery_quote is None
    assert current.catalog_context_verified and current.catalog_verified_address == ADDRESS
    assert context_equal(old, current) and same_variant(old, current)
    assert current.sales_channel == old.sales_channel and current.price_basis == old.price_basis
    assert current.unit_price == price and current.unit_price_unit == 'liter'
    assert current.nutrition.basis == '100g' and current.nutrition.kcal == 42
    assert current.observed_at != STAMP and not current.cache_hit
    assert all(url in current.evidence_urls for url in old.evidence_urls)
    expected_group = 'unavailable' if availability == 'unavailable' else 'address_catalog'
    assert access_group(current, SearchRequest(query='кола', location={'address': ADDRESS})) == expected_group
    assert old.model_dump() == before


@pytest.mark.asyncio
async def test_selected_card_does_not_inherit_hub_or_a_former_liter_price_basis():
    old = saved_offer().model_copy(update={
        'store': Store(id='old-hub', name='Прежний склад', address=ADDRESS),
        'store_context_verified': True, 'price_context_method': 'old_hub',
        'price_basis': 'liter', 'amount': None, 'amount_unit': 'unknown',
    })
    before = old.model_dump()
    reader = OzonSelected(SimpleNamespace())

    async def page(path):
        return product({'price': '79 ₽', 'originalPrice': '99 ₽'})

    reader.page = page
    current, = await reader.read_catalog([old])
    assert current.store is None and not current.store_context_verified
    assert not context_equal(old, current)  # A home card cannot refresh a saved warehouse identity.
    assert current.regular_price_rub == 99
    assert current.price_basis == 'package' and current.unit_price_unit == 'liter'
    assert current.unit_price == 79 and current.amount == 1000
    assert not same_variant(old, current)
    assert old.model_dump() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("gallery_sku", [SKU, "688374531"])
async def test_selected_address_card_binds_the_exact_gallery_to_the_refreshed_offer(gallery_sku):
    reader = OzonSelected(SimpleNamespace())
    old = saved_offer()
    photo = "https://ir.ozone.ru/s3/cola.webp"

    async def page(path):
        data = product({"price": "79 ₽"})
        data["widgetStates"]["webGallery-1"] = {"sku": gallery_sku, "coverImage": photo}
        return data

    reader.page = page
    current, = await reader.read_catalog([old])
    assert current.catalog_context_verified and current.price_rub == 79
    photos = saved_photo(current)
    if gallery_sku == SKU:
        assert photos["sku"] == SKU and photos["images"] == [photo]
        assert photos["observed_at"] == current.observed_at and "verification" not in photos
    else:
        assert photos is None


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', ['address', 'fresh', 'sku', 'price'])
async def test_unverified_selected_card_returns_no_new_offer(changed):
    old = saved_offer()
    before = old.model_dump()
    data = product({'price': '79 ₽'})
    states = data['widgetStates']
    if changed == 'address':
        states['addressBookBarWeb-1']['customCell']['cells'][0]['text']['text'] = 'Тестовая ул., 11 к. 1'
    elif changed == 'fresh':
        states['webDetailSKU-1']['isFresh'] = False
    elif changed == 'sku':
        states['webDetailSKU-1']['text'] = 'Артикул: 688374531'
    else:
        states['webPrice-1'] = {}
    reader = OzonSelected(SimpleNamespace())

    async def page(path):
        return data

    reader.page = page
    assert await reader.read_catalog([old]) == [None]
    assert old.model_dump() == before
