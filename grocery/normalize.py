from __future__ import annotations

import html
import math
import re

from .models import Nutrition, Offer


def clean(value) -> str:
    text = html.unescape(str(value or "")).replace("\u00ad", "").replace("\u200b", "").replace("\u2060", "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


def assorted_product(name):
    return bool(re.search(r"\bв ассортименте\b", clean(name).casefold()))


def number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    value = re.sub(r"(?<=\d)[\s\u202f\xa0]+(?=\d)", "", clean(value))
    m = re.search(r"-?\d+(?:[.,]\d+)?", value)
    return float(m[0].replace(",", ".")) if m else None


def distance(lat1, lon1, lat2, lon2) -> int:
    a, b = math.radians(lat1), math.radians(lat2)
    h = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return round(6371000 * 2 * math.asin(min(1, math.sqrt(h))))


def radius_bounds(latitude, longitude, radius_m):
    """Spherical bounding rectangle containing the whole requested radius."""
    angular = (radius_m + 1) / 6371000
    lat = math.radians(latitude)
    south, north = max(-math.pi/2, lat-angular), min(math.pi/2, lat+angular)
    if south <= -math.pi/2 or north >= math.pi/2:
        west, east = -180, 180
    else:
        dx = math.degrees(math.asin(min(1, math.sin(angular)/math.cos(lat))))
        west, east = longitude-dx, longitude+dx
    return math.degrees(north), math.degrees(south), west, east


_AMOUNT_UNIT = r"(?:кг|kg|гр|г|g|мл|ml|л|l|шт(?:ук(?:и|а)?)?|pcs)\b"
_DECIMAL = r"\d+(?:[.,]\d+)?"


def ambiguous_amount(name: str) -> bool:
    text = clean(name).lower()
    # 180/200 g and 0.8–0.9 kg describe alternatives/ranges, not a fixed weight.
    return bool(re.search(rf"{_DECIMAL}\s*(?:{_AMOUNT_UNIT})?\s*[/–—-]\s*{_DECIMAL}\s*{_AMOUNT_UNIT}", text)
                or re.search(rf"от\s*{_DECIMAL}\s*(?:{_AMOUNT_UNIT})?\s*до\s*{_DECIMAL}\s*{_AMOUNT_UNIT}", text))


_NET_AMOUNT = r'\b(?:масса|вес)\s+нетто\s*[:—-]?\s*(\d+(?:[.,]\d+)?)\s*(кг|kg|г|гр|g)\b'
_EDIBLE_AMOUNT = (r'\b(?:масса|вес)\s+(?:основного продукта|без\s+(?:заливки|глазури|панциря))'
                  r'\s*[:—-]?\s*(\d+(?:[.,]\d+)?)\s*(кг|kg|г|гр|g)\b')
_MASS_OR_VOLUME_UNIT = r"(кг|kg|г|гр|g|мл|ml|л|l)\b"
_MARKED_MULTIPACK = re.compile(
    r"(?<![\d.])(\d+)\s*(?:пак(?:ет(?:иков|ика|ик|ов|а)?)?|шт(?:ук(?:и|а)?)?|pcs)\.?\s*"
    r"(?:[xх×*]\s*|по\s+)(\d+(?:\.\d+)?)\s*" + _MASS_OR_VOLUME_UNIT
)


def amount_from_name(name: str) -> tuple[float | None, str]:
    text = clean(name).lower().replace(",", ".")
    text = re.sub(_EDIBLE_AMOUNT, ' ', text)
    if ambiguous_amount(text):
        return None, "unknown"
    if net := re.search(_NET_AMOUNT, text):
        return convert_amount(net[1], net[2])
    # Multi-packs: 4 x 125 g is 500 g, not 125 g. Also supports 125 g x 4.
    if marked := _MARKED_MULTIPACK.search(text):
        return convert_amount(int(marked[1]) * float(marked[2]), marked[3])
    units = _MASS_OR_VOLUME_UNIT
    for pattern, reverse in [(r"(\d+)\s*[xх×*]\s*(\d+(?:\.\d+)?)\s*" + units, False),
                             (r"(\d+(?:\.\d+)?)\s*" + units + r"\s*[xх×*]\s*(\d+)", True)]:
        m = re.search(pattern, text)
        if m:
            count, value, unit = (float(m[3]), float(m[1]), m[2]) if reverse else (float(m[1]), float(m[2]), m[3])
            amount, kind = convert_amount(value * count, unit)
            return amount, kind
    matches = list(re.finditer(r"(?<!\d)(\d+(?:\.\d+)?)\s*" + units, text))
    if matches:
        return convert_amount(float(matches[-1][1]), matches[-1][2])
    pieces = re.search(r"(?<![\d.])(\d+)\s*(?:шт(?:ук(?:и|а)?)?|pcs)\b", text)
    if pieces and int(pieces[1]) > 0:
        return int(pieces[1]), "piece"
    return None, "unknown"


def legacy_multipack_total(name: str, amount: float, unit: str) -> float | None:
    """Recognize saved amounts that used the inner packet as the retail package."""
    marked = _MARKED_MULTIPACK.search(clean(name).lower().replace(',', '.'))
    if not marked or (amount, unit) != convert_amount(marked[2], marked[3]):
        return None
    expected, expected_unit = convert_amount(int(marked[1]) * float(marked[2]), marked[3])
    if expected is not None and expected > amount and (expected,expected_unit) == amount_from_name(name):
        return expected
    return None


def convert_amount(value, unit: str) -> tuple[float | None, str]:
    n = number(value)
    if n is None or n <= 0:
        return None, "unknown"
    u = clean(unit).lower().rstrip(".")
    if u in ("кг", "kg", "килограмм"):
        return n * 1000, "g"
    if u in ("г", "гр", "g", "грамм"):
        return n, "g"
    if u in ("л", "l", "литр"):
        return n * 1000, "ml"
    if u in ("мл", "ml"):
        return n, "ml"
    return None, "unknown"


def nutrition_from_text(text: str, basis: str = "unknown") -> Nutrition:
    raw = clean(text).lower().replace(",", ".")
    if re.search(r"100\s*(?:г(?:рамм(?:ах|ов|а)?)?|гр|g)\b", raw):
        basis = "100g"
    elif re.search(r"100\s*(?:мл|ml)\b", raw):
        basis = "100ml"
    ranges: dict[str, list[float]] = {}
    for key, pat in {
        "protein": r"бел(?:ки|ков|ок)\s*[:–-]?\s*(\d+(?:\.\d+)?)",
        "fat": r"жир(?:ы|ов)?\s*[:–-]?\s*(\d+(?:\.\d+)?)",
        "carbs": r"углевод(?:ы|ов)?\s*[:–-]?\s*(\d+(?:\.\d+)?)",
        "fiber": r"(?:клетчатк[аи]|пищев(?:ые|ых)\s+волокн[аы])\s*[:–-]?\s*(\d+(?:\.\d+)?)",
        "kcal": r"(\d+(?:\.\d+)?)\s*ккал",
    }.items():
        values = [float(v) for v in re.findall(pat, raw)]
        if values:
            ranges[key] = [min(values), max(values)]
    # Conservative choice when different manufacturers have different labels.
    values = {k: r[1] if k == "kcal" else r[0] for k, r in ranges.items()}
    return Nutrition(basis=basis, ranges={k: v for k, v in ranges.items() if v[0] != v[1]},
                     evidence=clean(text)[:2000] or None, **values)


def nutrition_energy_conflicts(nutrition: Nutrition | dict) -> bool:
    read = nutrition.get if isinstance(nutrition, dict) else lambda key: getattr(nutrition, key)
    kcal = read('kcal')
    if read('basis') not in ('100g', '100ml') or type(kcal) not in (int, float) or not math.isfinite(kcal):
        return False
    # Use protein and fat alone, with room for rounding on the published label.
    minimum_energy = sum(factor * grams for nutrient, factor in (('protein', 4), ('fat', 9))
                         if type(grams := read(nutrient)) in (int, float) and math.isfinite(grams) and grams > 0)
    return kcal + 10 < minimum_energy


def finalize_offer(offer: Offer) -> Offer:
    if offer.amount is None and offer.price_basis not in {"kg", "liter"}:
        offer.amount, offer.amount_unit = amount_from_name(offer.name)
    evidence = offer.name + ' ' + (offer.nutrition.evidence or '')
    explicit = re.search(_EDIBLE_AMOUNT, evidence, re.I)
    if explicit and offer.edible_amount_g is None:
        value, _ = convert_amount(explicit[1], explicit[2].lower())
        if value and offer.amount_unit == 'g' and offer.amount and value <= offer.amount:
            offer.edible_amount_g = value
            offer.edible_amount_evidence = explicit.group(0)
    # Re-ranking after a changed size must not retain a previously computed ratio.
    offer.unit_price, offer.unit_price_unit = None, None
    if offer.price_basis == "kg":
        offer.unit_price, offer.unit_price_unit = offer.price_rub, "kg"
    elif offer.price_basis == "liter":
        offer.unit_price, offer.unit_price_unit = offer.price_rub, "liter"
    elif offer.price_basis == "piece":
        offer.unit_price, offer.unit_price_unit = offer.price_rub, "piece"
    elif offer.amount and offer.amount_unit in ("g", "ml"):
        offer.unit_price = round(offer.price_rub * 1000 / offer.amount, 2)
        offer.unit_price_unit = "kg" if offer.amount_unit == "g" else "liter"
    elif offer.amount and offer.amount_unit == 'piece':
        offer.unit_price, offer.unit_price_unit = round(offer.price_rub / offer.amount, 2), 'piece'
    if offer.amount is None and ambiguous_amount(offer.name) and offer.price_basis == 'package':
        warning = 'В названии указан диапазон или несколько вариантов массы. Точная масса упаковки и цена за кг/л неизвестны.'
        if warning not in offer.warnings:
            offer.warnings.append(warning)
    return offer
