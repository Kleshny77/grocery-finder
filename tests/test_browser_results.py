from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from grocery.browser_results import BrowserObservation, validate_observation
from grocery.models import SearchRequest
from grocery.ranking import access_group, rank


CURRENT = datetime(2026, 11, 13, 17, 30, tzinfo=timezone.utc)
REGISTRY = [{"id": "ozon_fresh", "catalog_implemented": True, "access_mode": "browser", "browser_assist": True}]


def payload():
    return {"source": "ozon_fresh", "query": "творог",
            "selected_address": "Москва, Амурская ул., 1А к3",
            "page_url": "https://www.ozon.ru/search/?text=творог&miniapp=supermarket",
            "captured_at": CURRENT.isoformat(),
            "fulfillment_evidence": "Курьером Ozon Fresh; выбран домашний адрес Амурская, 1А к3",
            "products": [{"id": "123", "name": "Творог 200 г", "url": "https://www.ozon.ru/product/tvorog-123/?miniapp=supermarket",
                          "price_rub": 100, "amount": 200, "amount_unit": "g", "available": True,
                          "availability_evidence": "В корзину; доставим курьером за 30 минут"}]}


def validated(data, tmp_path, registry=None):
    return validate_observation(BrowserObservation.model_validate(data), SearchRequest(query=data.get("query", "творог")),
                                REGISTRY if registry is None else registry, workspace=tmp_path, current_time=CURRENT)


def test_live_exact_home_observation_preserves_time_and_unknown_delivery_fee(tmp_path):
    result = validated(payload(), tmp_path)
    offer = result.offers[0]
    assert result.read_method == "agent_browser"
    assert offer.observed_at == CURRENT.isoformat()
    assert result.observed_at == offer.observed_at
    assert access_group(offer, SearchRequest(query="творог")) == "delivery_confirmed"
    assert offer.delivery_fee_rub is None and offer.minimum_order_rub is None
    assert offer.stock is None
    assert offer.nutrition.fiber is None
    assert result.browser_evidence["selected_address"] == payload()["selected_address"]


@pytest.mark.parametrize("offset", [-301, 31])
def test_stale_or_future_observation_is_rejected(tmp_path, offset):
    data = payload()
    data["captured_at"] = (CURRENT + timedelta(seconds=offset)).isoformat()
    with pytest.raises(ValueError, match="устарело|неверное время"):
        validated(data, tmp_path)


def test_timestamp_requires_timezone(tmp_path):
    data = payload()
    data["captured_at"] = CURRENT.replace(tzinfo=None).isoformat()
    with pytest.raises(ValueError, match="часовой пояс"):
        validated(data, tmp_path)


def test_another_building_is_not_accepted_as_home(tmp_path):
    data = payload()
    data["selected_address"] = "Москва, Амурская ул., 1А к2"
    with pytest.raises(ValueError, match="адрес не совпадает"):
        validated(data, tmp_path)


@pytest.mark.parametrize("url", ["https://www.ozon.ru/search/?text=творог",
                                  "https://www.ozon.ru/my/orderlist/?miniapp=supermarket",
                                  "https://www.ozon.ru/category/elektronika-15500/?miniapp=supermarket"])
def test_general_ozon_is_not_fresh_catalog(tmp_path, url):
    data = payload()
    data["page_url"] = url
    with pytest.raises(ValueError, match="страница Fresh"):
        validated(data, tmp_path)


@pytest.mark.parametrize("url", ["https://www.ozon.ru.evil.example/product/123/", "http://www.ozon.ru/product/123/",
                                  "https://user:secret@www.ozon.ru/product/123/", "https://www.ozon.ru:8443/product/123/"])
def test_wrong_origin_or_embedded_credentials_are_rejected(tmp_path, url):
    data = payload()
    data["products"][0]["url"] = url
    with pytest.raises(ValueError, match="официальный сайт"):
        validated(data, tmp_path)


@pytest.mark.parametrize("level", ["observation", "product", "nutrition"])
def test_extra_payload_is_not_accepted(level):
    data = payload()
    if level == "observation":
        data["account_token"] = "private"
    elif level == "product":
        data["products"][0]["delivery_fee_rub"] = 0
    else:
        data["products"][0]["nutrition"] = {"basis": "100g", "kcal": 80, "private_field": "private"}
    with pytest.raises(ValidationError):
        BrowserObservation.model_validate(data)


def test_unknown_availability_remains_unknown_and_cannot_win(tmp_path):
    data = payload()
    data["products"][0]["available"] = None
    result = validated(data, tmp_path)
    offer = result.offers[0]
    assert offer.availability == "unknown"
    request = SearchRequest(query="творог")
    assert access_group(offer, request) == "delivery_unconfirmed"
    assert rank(result.offers, request)["winners"]["price"] == {}
    data["products"][0]["available"] = "true"
    with pytest.raises(ValidationError):
        BrowserObservation.model_validate(data)


def test_visible_unavailable_evidence_cannot_be_marked_available(tmp_path):
    data = payload()
    data["products"][0]["availability_evidence"] = "Нет в наличии"
    with pytest.raises(ValueError, match="противоречит"):
        validated(data, tmp_path)


@pytest.mark.parametrize("evidence", ["Самовывоз из пункта выдачи Амурская, 1А к3", "Пункт Ozon — Амурская, 1А к3"])
def test_pickup_point_address_is_not_home_delivery(tmp_path, evidence):
    data = payload()
    data["fulfillment_evidence"] = evidence
    with pytest.raises(ValueError, match="доставки домой"):
        validated(data, tmp_path)


def test_milliliters_and_per_100g_label_are_preserved_without_density_assumption(tmp_path):
    data = payload()
    data["query"] = "молоко"
    data["products"][0].update({"name": "Молоко 930 мл", "amount": 930, "amount_unit": "ml",
                               "nutrition": {"basis": "100g", "kcal": 53, "protein": 3}})
    result = validated(data, tmp_path)
    offer = result.offers[0]
    assert offer.amount == 930 and offer.amount_unit == "ml"
    assert offer.unit_price_unit == "liter"
    assert offer.nutrition.basis == "100g" and offer.nutrition.kcal == 53
    comparison = rank(result.offers, SearchRequest(query="молоко"))
    assert comparison["winners"]["price"]["liter"].id == "123"
    assert comparison["winners"]["nutrition"] == {}


@pytest.mark.parametrize("field,value", [("amount_unit", "kg"), ("price_basis", "100g"), ("price_rub", float("inf")), ("amount", float("nan"))])
def test_unsupported_units_and_nonfinite_values_are_rejected(field, value):
    data = payload()
    data["products"][0][field] = value
    with pytest.raises(ValidationError):
        BrowserObservation.model_validate(data)


def test_closed_or_unimplemented_guard_cannot_submit_catalog(tmp_path):
    for changes in ({"catalog_implemented": False}, {"access_mode": "access_guard"}, {"service_closed": True}):
        registry = [REGISTRY[0] | changes]
        with pytest.raises(ValueError, match="ещё не подтверждено"):
            validated(payload(), tmp_path, registry)


def test_duplicate_products_and_external_screenshot_are_rejected(tmp_path):
    data = payload()
    data["products"].append(deepcopy(data["products"][0]))
    with pytest.raises(ValueError, match="повторяется"):
        validated(data, tmp_path)
    data = payload()
    data["screenshot_path"] = str(tmp_path / "outside.png")
    (tmp_path / "outside.png").write_bytes(b"not-a-screenshot")
    with pytest.raises(ValueError, match="из рабочей папки"):
        validated(data, tmp_path)


def test_evidence_urls_remove_tracking_and_product_qualifications_remain_visible(tmp_path):
    data = payload()
    data["page_url"] += "&session_token=private-tracking#account"
    data["products"][0]["url"] += "&at=private-tracking"
    data["products"][0]["notes"] = ["Значения КБЖУ усреднены производителем."]
    result = validated(data, tmp_path)
    assert "private-tracking" not in result.model_dump_json()
    assert result.browser_evidence["page_url"].endswith("miniapp=supermarket")
    assert "Значения КБЖУ усреднены производителем." in result.offers[0].warnings


def test_invalid_url_port_does_not_echo_its_value(tmp_path):
    data = payload()
    data["page_url"] = "https://www.ozon.ru:private-value/search/?miniapp=supermarket"
    with pytest.raises(ValueError) as error:
        validated(data, tmp_path)
    assert "private-value" not in str(error.value)


def test_chizhik_cart_button_cannot_override_the_retailer_stock_login_gate(tmp_path):
    data = payload()
    data.update(source="chizhik", page_url="https://chizhik.club/catalog/")
    data["products"][0]["url"] = "https://chizhik.club/product/123/"
    registry = [{"id": "chizhik", "catalog_implemented": True, "browser_assist": True,
                 "access_mode": "browser", "browser_stock_requires_login": True}]
    with pytest.raises(ValueError, match="скрывает актуальные остатки"):
        validated(data, tmp_path, registry)
    data["products"][0]["available"] = None
    candidate = validated(data, tmp_path, registry)
    assert access_group(candidate.offers[0], SearchRequest(query="творог")) == "delivery_unconfirmed"
    data["products"][0]["available"] = True
    data["stock_visibility_verified"] = True
    with pytest.raises(ValueError, match="видимое подтверждение"):
        validated(data, tmp_path, registry)
    data["stock_visibility_evidence"] = "После входа сайт открыл актуальные остатки для выбранной доставки."
    confirmed = validated(data, tmp_path, registry)
    assert access_group(confirmed.offers[0], SearchRequest(query="творог")) == "delivery_confirmed"


def test_real_empty_browser_search_requires_evidence_and_creates_no_offer(tmp_path):
    data = payload()
    data["products"] = []
    with pytest.raises(ValueError, match="пустой выборки"):
        validated(data, tmp_path)
    data["no_matches_evidence"] = "В полной видимой выдаче только сладкие детские продукты; обычного творога нет."
    result = validated(data, tmp_path)
    assert result.offers == []
    assert result.read_method == "agent_browser"
    assert result.browser_evidence["no_matches_evidence"] == data["no_matches_evidence"]


def test_flavored_children_curd_does_not_win_an_unqualified_plain_curd_query(tmp_path):
    data = payload()
    data["products"][0].update(name="Творог ФрутоНяня Малина 100 г", price_rub=1, amount=100)
    assert validated(data, tmp_path).offers == []
    data["query"] = "творог малина"
    assert len(validated(data, tmp_path).offers) == 1
