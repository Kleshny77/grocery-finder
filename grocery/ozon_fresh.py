"""Read-only Ozon Fresh browser adapter.

The normal browser can currently be rejected before an address is selected.
This is a network block, not evidence that the person must log in again.
The native widget parser is deliberately separate from address verification:
general Ozon product availability never proves Fresh delivery to a building.
"""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import parse_qs, quote, urlparse

from .access import access_failure
from .models import Nutrition, Offer, SearchRequest, SourceResult, now
from .normalize import amount_from_name, assorted_product, clean, finalize_offer, number, nutrition_from_text
from .product_media import image_url
from .ranking import relevance


BASE = "https://www.ozon.ru"
FRESH_URL = BASE + "/category/supermarket-25000/?miniapp=supermarket"
COMPOSER = BASE + "/api/composer-api.bx/page/json/v2?url="
NUTRIENT_RANGE = re.compile(r"\d+(?:[.,]\d+)?\s*[-–—]\s*\d+(?:[.,]\d+)?(?:\s*(?:г|g|ккал))?", re.I)
LABELED_NUTRIENT_RANGE = re.compile(
    rf"\b(?:бел(?:ки|ков|ок)|жир(?:ы|ов)?|углевод(?:ы|ов)|клетчатк[аи]|пищев(?:ые|ых)\s+волокн[аы])"
    rf"\s*[:=–—-]?\s*{NUTRIENT_RANGE.pattern}|{NUTRIENT_RANGE.pattern}\s*ккал\b", re.I,
)
NUTRIENT_BASIS = re.compile(r"\b100\s*(г(?:рамм(?:ах|ов|а)?)?|гр|g|мл|ml)\b", re.I)


class OzonFreshAccess:
    id, name = "ozon_fresh", "Ozon Fresh"
    background_http = True

    def __init__(self, transport):
        self.http = transport.http

    async def search(self, req):
        response = await self.http.get(FRESH_URL, timeout=8)
        failure = access_failure(self.id, self.name, response)
        if failure:
            return failure
        return SourceResult(source=self.id, status="partial", read_method="access_check",
            message="Витрина Ozon Fresh ответила. Фоновый каталог с ценами для выбранного дома ещё не подключён.")

# Only booleans leave the page. The report's IP/incident number, account data,
# saved addresses, cookies and tokens are not returned or persisted in results.
READ_STATE = r"""() => {
 const text=document.body?.innerText || '';
 return {
  blocked:/Похоже, нет\s*соединения|доступ\s+(?:временно\s+)?ограничен|abt-challenge/i.test(text),
  manualCheck:/подтвердите,? что вы не робот|проверка безопасности|введите символы с картинки/i.test(text),
  freshInput:!!document.querySelector('input[placeholder="Найти с быстрой доставкой"]')
 };
}"""

FETCH_PAGE = r"""async url => {
 const response=await fetch(url,{method:'GET',credentials:'include',cache:'no-store',headers:{Accept:'application/json'}});
 let data=null;try {data=await response.json()} catch {}
 return {status:response.status,data};
}"""


def widgets(data: dict, name: str):
    states = data.get("widgetStates")
    if not isinstance(states, dict):
        return
    for key, value in states.items():
        if key != name and not key.startswith(name + "-"):
            continue
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                continue
        if isinstance(value, dict):
            yield value


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def atom_text(value) -> str:
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        for key in ("price", "text", "textDS", "content", "value"):
            if isinstance(value.get(key), (str, dict)):
                result = atom_text(value[key])
                if result:
                    return result
    return ""


def money(value) -> float | None:
    text = atom_text(value)
    # Ambiguous ranges and per-kg offers must not become package prices.
    if re.search(r"от\s|\d\s*[–—-]\s*\d|(?:/|\bза)\s*(?:\d+(?:[.,]\d+)?\s*)?(?:кг|kg|г|гр|g|мл|ml|л|l)\b", text, re.I):
        return None
    if not re.search(r"₽|\bруб\.?\b|\bRUB\b", text, re.I):
        return None
    result = number(text)
    return result if result is not None and result > 0 else None


def parse_tiles(data: dict) -> list[dict]:
    """Return declared product fields, not recommendations or arbitrary text."""
    found, seen = [], set()
    for widget in ("tileGridDesktop", "searchResultsV2"):
        for state in widgets(data, widget):
            for item in state.get("items") or []:
                if not isinstance(item, dict):
                    continue
                identifier = item.get("sku") or item.get("skuId") or item.get("id")
                if not identifier or not str(identifier).isdigit():
                    continue
                id = str(identifier)
                if id in seen:
                    continue
                nodes = list(walk(item))
                name = next((atom_text(node) for node in nodes if node.get("id") == "name" or
                             (node.get("testInfo") or {}).get("automatizationId") == "tile-name"), "")
                price = old = None
                for node in nodes:
                    entries = node.get("price")
                    if not isinstance(entries, list):
                        continue
                    price = next((money(entry.get("text")) for entry in entries if isinstance(entry, dict) and entry.get("textStyle") == "PRICE"), None)
                    old = next((money(entry.get("text")) for entry in entries if isinstance(entry, dict) and entry.get("textStyle") == "ORIGINAL_PRICE"), None)
                    if price:
                        break
                # A tile's highlighted price can require an Ozon bank card.
                # It is not payable without a matching webPrice breakdown.
                if name:
                    seen.add(id)
                    found.append({"id": id, "name": name, "tile_price": price, "old_price": old})
    return found


def _characteristic_nutrients(characteristics):
    for title, value in characteristics:
        label = clean(title).lower()
        row = nutrition_from_text(title + ": " + value)
        basis = row.basis
        if basis == "unknown":
            continue
        values = row.model_dump(include={"kcal", "protein", "fat", "carbs", "fiber"}, exclude_none=True)
        # Ozon often separates «Белки, г/100 г» from its numeric value. A
        # denominator in this same row is required; other rows do not inherit it.
        field = next((key for key, pattern in (
            ("protein", r"\bбел(?:ки|ков|ок)\b"), ("fat", r"\bжир(?:ы|ов)?\b"),
            ("carbs", r"\bуглевод(?:ы|ов)\b"), ("fiber", r"клетчатк|пищев.{0,5}волокн"),
            ("kcal", r"ккал")) if re.search(pattern, label)), None)
        interval = bool(row.ranges or LABELED_NUTRIENT_RANGE.search(value))
        if field:
            raw = clean(value)
            if NUTRIENT_RANGE.fullmatch(raw):
                interval = True
            elif re.fullmatch(r"\s*\d+(?:[.,]\d+)?\s*(?:г|g|ккал)?\s*", raw, re.I):
                numeric = number(value)
                if numeric is not None and numeric >= 0:
                    values[field] = numeric
        yield basis, values, title + ": " + value, interval


def label_nutrition(characteristics: list[tuple[str, str]], preferred_unit: str = "g") -> Nutrition:
    """Keep explicit per-100 characteristic rows separate by denominator."""
    groups: dict[str, dict] = {"100g": {}, "100ml": {}}
    evidence: dict[str, list] = {"100g": [], "100ml": []}
    for basis, values, text, _ in _characteristic_nutrients(characteristics):
        if values:
            groups[basis].update(values)
            evidence[basis].append(text)
    preference = ("100ml", "100g") if preferred_unit == "ml" else ("100g", "100ml")
    for basis in preference:
        if groups[basis]:
            return Nutrition(basis=basis, evidence="; ".join(evidence[basis])[:2000], **groups[basis])
    return Nutrition()


def _widget_nutrients(data):
    for state in widgets(data, "webNutritionInfo"):
        subtitle = clean(state.get("valuesSubtitle"))
        basis = nutrition_from_text(subtitle).basis
        if basis == "unknown" or re.search(r"(?:1|одн\w*)\s+порци", subtitle, re.I):
            continue
        values, evidence = [], []
        interval = False
        for entry in state.get("values") or []:
            if not isinstance(entry, dict):
                continue
            label = clean(entry.get("label")).lower()
            raw = clean(entry.get("value"))
            field = next((key for key, pattern in (
                ("protein", r"белки|protein"), ("fat", r"жиры|^fat$"),
                ("carbs", r"углеводы|carbohydrate"), ("fiber", r"клетчатк|пищев.{0,5}волокн|fiber"),
                ("kcal", r"ккал|calorie")) if re.search(pattern, label)), None)
            if field is None:
                continue
            if NUTRIENT_RANGE.fullmatch(raw):
                interval = True
            elif re.fullmatch(r"\d+(?:[.,]\d+)?(?:\s*(?:г|g|ккал))?", raw, re.I):
                numeric = number(raw)
                if numeric is not None and numeric >= 0:
                    values.append((field, numeric))
                    evidence.append(clean(entry.get("label")) + ": " + raw)
        yield basis, values, "; ".join([subtitle, *evidence]), interval


def widget_nutrition(data: dict) -> Nutrition:
    """Read the native nutrition block only with its explicit 100 g/ml subtitle."""
    for basis, values, evidence, _ in _widget_nutrients(data):
        if values:
            return Nutrition(basis=basis, evidence=evidence, **dict(values))
    return Nutrition()


def _exact_nutrition(data, characteristic_groups, preferred_unit):
    seen = {}
    candidates = []

    def agrees(basis, values, evidence, interval):
        bases = {"100ml" if unit.lower() in {"мл", "ml"} else "100g" for unit in NUTRIENT_BASIS.findall(evidence)}
        return not interval and (not values or bases == {basis}) and all(
            seen.setdefault((basis, field), value) == value for field, value in values)

    for basis, values, evidence, interval in _widget_nutrients(data):
        if not agrees(basis, values, evidence, interval):
            return Nutrition()
        if values:
            candidates.append(Nutrition(basis=basis, evidence=evidence, **dict(values)))

    for group in characteristic_groups:
        values_by_basis, evidence_by_basis = {}, {}
        for basis, values, evidence, interval in _characteristic_nutrients(group):
            if not agrees(basis, values.items(), evidence, interval):
                return Nutrition()
            if values:
                values_by_basis.setdefault(basis, {}).update(values)
                evidence_by_basis.setdefault(basis, []).append(evidence)
        for basis, values in values_by_basis.items():
            evidence = "; ".join(evidence_by_basis[basis])[:2000]
            candidates.append(Nutrition(basis=basis, evidence=evidence, **values))

    preferred_basis = "100ml" if preferred_unit == "ml" else "100g"
    return max(candidates, key=lambda row: (
        sum(getattr(row, field) is not None for field in ("kcal", "protein", "fat", "carbs")),
        row.basis == preferred_basis,
    ), default=Nutrition())


def product_images(data, expected_id):
    galleries = list(widgets(data, "webGallery"))
    if any(str(gallery.get("sku")) != expected_id for gallery in galleries):
        return []
    images = []
    for gallery in galleries:
        images.append(gallery.get("coverImage"))
        entries = gallery.get("images")
        if isinstance(entries, list):
            images.extend(entry.get("src") for entry in entries if isinstance(entry, dict))
    return list(dict.fromkeys(url for value in images if (url := image_url("ozon_fresh", value))))[:10]


def _product_fields(data: dict, expected_id: str, *, require_name: bool) -> dict | None:
    declared = set()
    for state in widgets(data, "webDetailSKU"):
        for node in walk(state):
            for key in ("sku", "text"):
                text = atom_text(node.get(key))
                match = re.fullmatch(r"(?:Артикул\s*:\s*)?(\d{6,})", text, re.I)
                if match:
                    declared.add(match[1])
    if declared != {str(expected_id)}:
        return None
    titles = {title.casefold(): title for heading in widgets(data, "webProductHeading")
              if isinstance(raw_title := heading.get("title"), str) and (title := clean(raw_title))}
    if len(titles) > 1 or require_name and not titles:
        return None
    characteristic_groups = []
    ingredients = None
    for state in widgets(data, "webShortCharacteristics"):
        group = []
        for characteristic in state.get("characteristics") or []:
            if not isinstance(characteristic, dict):
                continue
            title = atom_text(characteristic.get("title"))
            values = [atom_text(value) for value in characteristic.get("values") or []]
            if ingredients is None and title.lower().strip() == "состав":
                ingredients = ", ".join(values) or None
            if not require_name:
                values = [", ".join(values)]
            if title and values:
                group.extend((title, value) for value in values if value)
        characteristic_groups.append(group)
    name = next(iter(titles.values()), "")
    _, unit = amount_from_name(name)
    if require_name:
        nutrition = _exact_nutrition(data, characteristic_groups, unit)
    else:
        nutrition = widget_nutrition(data)
        if nutrition.basis == "unknown":
            nutrition = label_nutrition([row for group in characteristic_groups for row in group], unit)
    return {"id": str(expected_id), "name": name,
            "ingredients": ingredients,
            "images": product_images(data, str(expected_id)),
            "nutrition": nutrition}


def parse_product_fields(data: dict, expected_id: str) -> dict | None:
    """Read exact PDP name, photos and label independently of the price widgets."""
    if any(widget.get("isFresh") is False for widget in widgets(data, "webDetailSKU")):
        return None
    fields = _product_fields(data, expected_id, require_name=True)
    return fields if fields and not assorted_product(fields["name"]) else None


def parse_product_price(data: dict) -> dict | None:
    """Read the native price breakdown after the caller has matched the SKU."""
    prices = set()
    for state in widgets(data, "webPrice"):
        ordinary = money(state.get("price"))
        card = money(state.get("cardPrice"))
        if ordinary is not None or card is not None:
            availability = state.get("isAvailable")
            prices.add((ordinary, card, money(state.get("originalPrice")),
                        availability if isinstance(availability, bool) else None))
    if len(prices) != 1:
        return None
    ordinary, card, regular, availability = prices.pop()
    # No fallback to the highlighted tile price: it may be a bank-card offer.
    return {"price": ordinary or card, "bank_price_rub": card, "regular_price": regular,
            "requires_loyalty": ordinary is None, "available": availability}


def parse_product(data: dict, expected_id: str) -> dict | None:
    """Use explicit ordinary-bank price and availability from a matching SKU."""
    if (price := parse_product_price(data)) and (fields := _product_fields(data, expected_id, require_name=False)):
        return fields | price
    return None


def fresh_search_path(url: str, query: str) -> str | None:
    """Accept only the native Fresh search URL generated by the page itself."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != "www.ozon.ru":
        return None
    params = parse_qs(parsed.query)
    if params.get("miniapp") != ["supermarket"] or params.get("text") != [query]:
        return None
    if not (parsed.path.startswith("/category/") or parsed.path == "/search/"):
        return None
    return parsed.path + "?" + parsed.query


class OzonFresh:
    id, name = "ozon_fresh", "Ozon Fresh"

    def __init__(self, transport):
        self.t = transport

    def _state_result(self, state: dict) -> SourceResult | None:
        if state.get("blocked"):
            return SourceResult(source=self.id, status="network_blocked", truncated=True, read_method="access_check",
                message="Ozon Fresh отклонил обычное соединение с каталогом. Выбранный адрес и наличие не проверены; повторная авторизация не запрашивается.")
        if state.get("manualCheck"):
            return SourceResult(source=self.id, status="needs_login", truncated=True, read_method="access_check",
                message="Ozon Fresh просит пройти проверку сайта в отдельном окне браузера. Пароль и код остаются в магазине.")
        if not state.get("freshInput"):
            return SourceResult(source=self.id, status="partial", truncated=True, read_method="access_check",
                message="Адресный каталог Ozon Fresh не подтвердился; обычный маркетплейс не используется вместо Fresh.")
        return None

    async def _page_json(self, page, path: str) -> dict:
        result = await page.evaluate(FETCH_PAGE, COMPOSER + quote(path, safe=""))
        if result.get("status") in (403, 429):
            return {}
        if result.get("status") != 200 or not isinstance(result.get("data"), dict):
            raise RuntimeError("Ozon Fresh не вернул текущие данные каталога.")
        return result["data"]

    async def search(self, req: SearchRequest) -> SourceResult:
        lock = self.t.locks.setdefault(self.id, asyncio.Lock())
        async with lock:
            page = await self.t.page(self.id)
            await page.goto(FRESH_URL, wait_until="domcontentloaded", timeout=30000)
            state = await page.evaluate(READ_STATE)
            early = self._state_result(state)
            if early:
                return early
            field = page.get_by_placeholder("Найти с быстрой доставкой", exact=True)
            await field.fill(req.query)
            await field.press("Enter")
            try:
                await page.wait_for_url(lambda url: fresh_search_path(str(url), req.query) is not None, timeout=12000)
            except Exception:
                return SourceResult(source=self.id, status="partial", truncated=True, read_method="access_check",
                    message="Ozon Fresh не подтвердил адресный режим поисковой страницы; результаты общего маркетплейса исключены.")
            path = fresh_search_path(page.url, req.query)
            data = await self._page_json(page, path)
            if not data:
                return SourceResult(source=self.id, status="network_blocked", truncated=True, read_method="access_check",
                    message="Ozon Fresh отклонил чтение текущего каталога; наличие и доставка не подтверждены.")
            observed, offers = now(), []
            for tile in parse_tiles(data)[:req.per_source_limit]:
                detail_path = "/product/" + tile["id"] + "/?miniapp=supermarket"
                detail = parse_product(await self._page_json(page, detail_path), tile["id"])
                if not detail:
                    continue
                amount, unit = amount_from_name(detail["name"] or tile["name"])
                offer = finalize_offer(Offer(id=tile["id"], source=self.id, name=detail["name"] or tile["name"],
                    price_rub=detail["price"], regular_price_rub=detail["regular_price"], requires_loyalty=detail["requires_loyalty"],
                    amount=amount, amount_unit=unit, url=BASE + detail_path, nutrition=detail["nutrition"],
                    fulfillment="delivery_candidate", availability="unknown", stock=None, observed_at=now(),
                    delivery_address_verified=False, store_context_verified=False,
                    evidence_urls=[BASE + path, COMPOSER + quote(detail_path, safe="")],
                    warnings=["Точный домашний адрес и склад Fresh не подтверждены. Это кандидат каталога, не доступное предложение доставки.",
                              "Доставка, минимальный заказ и точный остаток неизвестны; поиск неполный."]))
                if relevance(offer, req):
                    offers.append(offer)
            return SourceResult(source=self.id, status="partial", offers=offers, truncated=True, observed_at=observed, read_method="native_browser",
                message="Свежие кандидаты поисковой страницы Fresh. Подтверждение домашнего адреса и склада ещё не реализовано; в рекомендации по наличию они не входят.")
