"""Globus displays a mass rate and sometimes an estimate for a variable piece."""
from decimal import Decimal
import re

from .normalize import clean


WEIGHT_PACKAGE_TYPES = ("weight", "weight-by-piece")
DISPLAY_MASS = {"100 г": 100, "1 кг": 1000, "кг": 1000}
ESTIMATED_MASS = re.compile(r"1 (шт|уп) ~\s*([1-9][0-9]{0,4})\s*г")


def has_weight_fields(row):
    sku = str(row.get("id") or "")
    return (row.get("package_type") in WEIGHT_PACKAGE_TYPES or sku.endswith("_KG")
            or clean(row.get("unit_price_text")).casefold() in DISPLAY_MASS)


def weight_display(row):
    amount = row.get("price")
    grams = DISPLAY_MASS.get(clean(row.get("unit_price_text")).casefold())
    display = row.get("price_representation")
    if (row.get("package_type") not in WEIGHT_PACKAGE_TYPES or grams is None
            or type(amount) is not int or amount <= 0 or not isinstance(display, dict)
            or type(display.get("main_value")) is not int or amount != display["main_value"]):
        return None
    return amount, grams


def rubles_per_kg(kopecks, grams):
    return kopecks * 10 / grams


def whole_grams(value):
    if type(value) not in (int, float):
        return None
    grams = Decimal(str(value)) * 1000
    return int(grams) if grams.is_finite() and grams > 0 and grams == grams.to_integral_value() else None


def weight_price_details(row, displayed, grams, selected):
    """Keep the original denominator and the seller's one-piece estimate separate."""
    details = {"display_price_rub": selected / 100, "display_mass_g": grams}
    if row.get("package_type") == "weight":
        if row.get("unit_basket_text") == "кг":
            minimum = whole_grams(row.get("basket_min_volume"))
            step = whole_grams(row.get("basket_step"))
            if minimum and step:
                details.update(minimum_order_g=minimum, order_step_g=step)
        return details
    details["sold_by_piece"] = True
    if selected != displayed or row.get("package_type") != "weight-by-piece":
        return details
    weight = ESTIMATED_MASS.fullmatch(clean(row.get("weight_text")).casefold())
    order_price = row.get("order_price")
    if (not weight or weight[1] != row.get("unit_basket_text")
            or type(order_price) is not int or order_price <= 0):
        return details
    estimated_grams = int(weight[2])
    # The source rounds its approximate mass calculation to a kopeck.
    if abs(Decimal(order_price) - Decimal(displayed) * estimated_grams / grams) >= 1:
        return details
    details.update(estimated_piece_rub=order_price / 100, estimated_piece_g=estimated_grams,
                   estimated_piece_unit=weight[1])
    minimum = row.get("basket_min_volume")
    if type(minimum) is int and minimum > 1:
        details["minimum_pieces"] = minimum
    return details
