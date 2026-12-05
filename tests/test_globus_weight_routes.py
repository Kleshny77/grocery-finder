"""No retailer or routing calls: weighted rates cannot become a walk's cash total."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from grocery.discounts import checkout_prices
from grocery.route_validation import REASONS, item_issue
from grocery.wish_walk import render, routes


SKU = "000000000000743914_ST"
WEIGHT_SKU = "000000000000743914_KG"


def product(**changes):
    row = {"source": "globus", "sales_channel": "direct", "id": SKU, "catalog_product_id": SKU,
           "uid": SKU, "stop": 1, "name": "Тестовый товар", "price_rub": 80.0, "regular_price_rub": 200.0,
           "price_basis": "package", "observed_at": datetime.now(timezone.utc).isoformat(),
           "fulfillment": "pickup", "availability": "confirmed", "stock": 8,
           "store_context_verified": True,
           "store": {"id": "5017", "name": "Глобус", "address": "Публичный адрес магазина",
                     "latitude": 55.8, "longitude": 37.7}}
    return row | changes


def walk(rows, choices=None):
    data = {"quotes": rows, "matrix": [[0, 100], [100, 0]],
            "coords": [(37.7, 55.8), (37.701, 55.801)], "today": []}
    selected = choices if choices is not None else [{"original": row} for row in rows]
    return data, selected


def route_item(offer, **changes):
    return {"offer": offer, "quantity": 1, "price_fresh": True,
            "observation": {"state": "fresh", "discount_confirmed": True}} | changes


@pytest.mark.parametrize("basis", ["kg", "liter"])
def test_legacy_walk_skips_rates_without_a_confirmed_purchase_amount(basis):
    row = product(price_basis=basis)
    assert checkout_prices(row, 1)["total_rub"] is None
    data, choices = walk([row])
    before = deepcopy((data, choices))
    assert routes(data, choices) == {}
    assert "Подтверждённых выбранных акций" in render("<!--wishlist-routes-->", data, choices)
    assert (data, choices) == before


@pytest.mark.parametrize("basis", [None, "package", "piece"])
def test_old_globus_kg_article_cannot_be_charged_as_one_package(basis):
    row = product(id=WEIGHT_SKU, catalog_product_id=WEIGHT_SKU, uid=WEIGHT_SKU)
    if basis is None:
        row.pop("price_basis")
    else:
        row["price_basis"] = basis
    data, choices = walk([row])
    assert routes(data, choices) == {}
    # A saved positive quote must not defeat the historical-price guard.
    item = route_item(row, purchase_quote={"total_rub": 80})
    assert item_issue(item, "store_or_pickup", discounts_only=False) == "needs_refresh"


@pytest.mark.parametrize("basis", [None, "package", "piece"])
def test_confirmed_package_walk_keeps_legacy_default_and_cash(basis):
    row = product()
    if basis is None:
        row.pop("price_basis")
    else:
        row["price_basis"] = basis
    data, choices = walk([row])
    before = deepcopy((data, choices))
    plans = routes(data, choices)
    assert set(plans) == {"short", "main", "long"}
    for plan in plans.values():
        assert plan["cash"] == 80 and plan["n"] == 1 and plan["m"] == 200
        assert plan["stops"][0]["items"] == [row]
    assert "80,00 ₽" in render("<!--wishlist-routes-->", data, choices)
    assert item_issue(route_item(row), "store_or_pickup", discounts_only=False) is None
    assert (data, choices) == before


def test_mixed_walk_retains_packages_and_does_not_add_the_weight_rate_to_cash():
    packaged = product()
    weighted = product(id=WEIGHT_SKU, catalog_product_id=WEIGHT_SKU, uid=WEIGHT_SKU,
                       price_basis="kg", price_rub=100, regular_price_rub=200)
    data, choices = walk([packaged, weighted])
    plan = routes(data, choices)["main"]
    assert plan["cash"] == 80 and plan["n"] == 1
    assert plan["stops"][0]["items"] == [packaged]


def test_walk_sums_confirmed_checkout_amounts_instead_of_raw_display_amounts():
    first = product(price_rub=10.005, regular_price_rub=30)
    second = product(id="second", catalog_product_id="second", uid="second", price_rub=10.005, regular_price_rub=30)
    assert checkout_prices(first, 1)["total_rub"] == 10.01
    data, choices = walk([first, second])
    assert routes(data, choices)["main"]["cash"] == 20.02


@pytest.mark.parametrize("changes", [
    {"price_is_reference_only": True}, {"price_audience": "personal"},
    {"price_valid_until": "2000-01-01T00:00:00+00:00"}, {"applied_min_quantity": 2},
])
def test_walk_rejects_other_quotes_without_an_actual_one_item_total(changes):
    row = product(**changes)
    assert checkout_prices(row, 1)["total_rub"] is None
    data, choices = walk([row])
    assert routes(data, choices) == {}


@pytest.mark.parametrize("basis", ["kg", "liter"])
@pytest.mark.parametrize("discounts_only", [False, True])
def test_normal_route_requires_weight_or_volume_without_a_multibuy_message(basis, discounts_only):
    row = product(price_basis=basis)
    assert item_issue(route_item(row), "store_or_pickup", discounts_only=discounts_only) == "weight_required"
    assert "масса" in REASONS["weight_required"] and "объём" in REASONS["weight_required"]


def test_existing_package_quantity_condition_is_preserved():
    row = product(applied_min_quantity=2)
    assert item_issue(route_item(row), "store_or_pickup", discounts_only=False) == "quantity_condition_not_met"


def test_globus_legacy_guard_does_not_reinterpret_another_source_package():
    row = product(source="fixture_retail", id=WEIGHT_SKU, catalog_product_id=WEIGHT_SKU)
    row.pop("price_basis")
    assert item_issue(route_item(row), "store_or_pickup", discounts_only=False) is None
    data, choices = walk([row])
    assert routes(data, choices)["main"]["cash"] == 80


def test_newer_rate_quote_does_not_enter_an_older_package_walk():
    old = product(source="fixture_retail")
    current = old | {"price_basis": "kg", "observed_at": (
        datetime.fromisoformat(old["observed_at"]) + timedelta(seconds=1)).isoformat()}
    data, choices = walk([old], [{"original": old, "current": current}])
    assert routes(data, choices) == {}
