import pytest

from grocery.milti import parse_menu, selected_context
from grocery.models import SearchRequest


def card(sid="19", unit="г", percent="35"):
    return f'''<div class="catalog-item" data-seller-product_id="{sid}" data-product_id="13">
      <div class="meal-card__name">Куриная грудка</div><div class="hidden">
      <div class="meal-card__weight">350</div><div class="meal-card__weight_unit">Вес, {unit}</div>
      <div class="meal-card__proteins">13,0</div><div class="meal-card__fats">11</div>
      <div class="meal-card__carbohydrates">15,6</div><div class="meal-card__calories">217</div></div>
      <div class="meal-card__box_price" data-price="270" data-discount-percent="{percent}"></div></div>'''


def data(stock=15):
    return {"enabled_products": {"3": [19, 20]}, "use_remainder": {"3": True},
            "discount": {"3": .65}, "remainder": {"3": {"19": stock}}}


def offers(html, context=None, **selected):
    return parse_menu(html + 'кКал/100 г Белки, г/100 г', context or data(),
        {"current_seller_products": [19], "city_id": 1, "delivery_point_id": 3525, **selected},
        SearchRequest(query="куриная грудка"), 3, "Москва, Амурская 1Ак3")


def test_catalog_restrictions_dedup_discount_and_label():
    rows = offers(card() + card() + card("20"))
    assert len(rows) == 1
    o = rows[0]
    assert o.price_rub == 176  # JS Math.round(175.5), not bankers' rounding.
    assert o.regular_price_rub == 270 and o.amount == 350
    assert o.nutrition.basis == "100g" and o.nutrition.protein == 13
    assert o.nutrition.fiber is None
    assert o.catalog_context_verified and not o.delivery_address_verified
    assert not o.store_context_verified and o.store is None


@pytest.mark.parametrize("stock,status", [(0, "unavailable"), (None, "unknown"), (15, "confirmed")])
def test_stock_is_not_invented(stock, status):
    assert offers(card(), data(stock))[0].availability == status


def test_personal_discount_and_volume_do_not_change_label_basis():
    o = offers(card(unit="мл"), product_data={"19": {"discount-percent": 70, "is-discount-personal": 1}})[0]
    assert o.price_rub == 270 and o.amount_unit == "ml" and o.nutrition.basis == "100g"


@pytest.mark.parametrize("address,mode", [("1Ак1", 3), ("1Ак3", 1)])
def test_wrong_saved_house_or_mode_is_rejected(address, mode):
    html = f"var address_info={{}}; var delivery_info={{'purchase_type': {mode}}}; init_address('Москва, Амурская улица, д. {address}', delivery_info, address_info);"
    with pytest.raises(ValueError):
        selected_context(html, "Москва, Амурская улица, 1А корпус 3", 3)


def test_saved_address_not_request_echo_is_used():
    html = "var address_info={\"discount\":{}}; var delivery_info={'purchase_type': 3}; init_address('Москва, Амурская улица, д. 1Ак3', delivery_info, address_info);"
    address, context = selected_context(html, "Москва, Амурская улица, 1А корпус 3", 3)
    assert address.endswith('д. 1Ак3') and context == {"discount": {}}
