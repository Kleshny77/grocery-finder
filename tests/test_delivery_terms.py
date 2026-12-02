import pytest
from pydantic import ValidationError

from grocery.models import DeliveryQuote, Offer, SearchRequest, Store
from grocery.ranking import access_group, metrics


def delivery_offer(**fields):
    request = SearchRequest(query="творог")
    return Offer(id="curd", source="lavka", name="Творог 200 г", price_rub=100,
                 amount=200, amount_unit="g", fulfillment="delivery", availability="confirmed",
                 delivery_address_verified=True, delivery_verified_address=request.location.address,
                 store=Store(id="depot", name="Склад", address="Москва, другой адрес склада", distance_m=5000),
                 minimum_order_rub=0, **fields)


@pytest.mark.parametrize("quote", [
    DeliveryQuote(eta_text="5–10 минут", quoted_at="2026-11-13T12:00:00+03:00"),
    DeliveryQuote(courier_fee_rub=94, robot_fee_rub=0, free_delivery_from_rub=2150,
                  quoted_at="2026-11-13T12:00:00+03:00"),
    DeliveryQuote(quote_context="cart", quoted_cart_total_rub=2500, courier_fee_rub=0,
                  free_delivery_from_rub=2150, quoted_at="2026-11-13T12:00:00+03:00"),
    DeliveryQuote(robot_available=True, robot_fee_rub=None),
])
def test_service_quote_or_eta_range_does_not_create_payable_delivery_total(quote):
    offer = delivery_offer(delivery_quote=quote)
    result = metrics(offer, SearchRequest(query="творог"))
    assert offer.delivery_fee_rub is None
    assert result["checkout_total_rub"] is None
    assert result["delivery_total_known"] is False
    assert result["comparison_includes_delivery"] is False
    assert result["comparison_unit_price"] == 500


def test_explicit_verified_fee_and_minimum_keep_checkout_arithmetic():
    offer = delivery_offer(delivery_fee_rub=94, delivery_quote=DeliveryQuote(robot_fee_rub=0))
    result = metrics(offer, SearchRequest(query="творог", quantity=2))
    assert result["goods_total_rub"] == 200
    assert result["checkout_total_rub"] == 294
    assert result["delivery_total_known"] is True
    assert result["comparison_includes_delivery"] is True
    assert result["comparison_unit_price"] == 735


def test_shipping_terms_do_not_verify_recipient_address():
    offer = delivery_offer(delivery_quote=DeliveryQuote(eta_text="5–10 минут", courier_fee_rub=94))
    offer.delivery_verified_address = "Москва, Амурская улица, 1А корпус 2"
    assert access_group(offer, SearchRequest(query="творог")) == "delivery_unconfirmed"


def test_quote_has_no_default_prices_and_preserves_explicit_zero():
    quote = DeliveryQuote()
    assert all(value is None for key, value in quote.model_dump().items() if key != "quote_context")
    offer = delivery_offer(delivery_quote={"robot_fee_rub": 0})
    restored = Offer.model_validate(offer.model_dump())
    assert isinstance(restored.delivery_quote, DeliveryQuote)
    assert restored.delivery_quote.robot_fee_rub == 0
    assert restored.delivery_quote.courier_fee_rub is None
    assert restored.delivery_fee_rub is None


@pytest.mark.parametrize("field", ["quoted_cart_total_rub", "courier_fee_rub", "robot_fee_rub", "free_delivery_from_rub"])
def test_negative_shipping_terms_are_rejected(field):
    with pytest.raises(ValidationError):
        DeliveryQuote(**{field: -1})
