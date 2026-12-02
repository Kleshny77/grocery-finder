"""Anonymous address-selected Milti catalog, using the site's own HTTP flow."""
from __future__ import annotations

import ast
import json
import math
import re
from html.parser import HTMLParser

import httpx
from .budget import BudgetClient

from .models import Nutrition, Offer, SourceResult
from .normalize import clean, finalize_offer, number
from .ranking import normalized_address, relevance

BASE = "https://www.mealty.ru"
CTRL = r"\mara\ctrl\cms_module\module_cart"


class MenuParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.row, self.depth, self.fields = [], None, 0, []

    def handle_starttag(self, tag, attributes):
        if tag != "div":
            return
        attrs = dict(attributes)
        classes = (attrs.get("class") or "").split()
        if self.row is None:
            if "catalog-item" not in classes:
                return
            self.row = {"seller_id": attrs.get("data-seller-product_id"),
                        "id": attrs.get("data-product_id"), "classes": classes}
            self.depth, self.fields = 0, []
        self.depth += 1
        for cls in classes:
            if cls.startswith("meal-card__"):
                field = cls.removeprefix("meal-card__")
                self.fields.append((self.depth, field))
                if field == "box_price":
                    self.row["price_attributes"] = attrs

    def handle_data(self, data):
        if self.row is not None:
            for _, field in self.fields:
                self.row[field] = self.row.get(field, "") + data

    def handle_endtag(self, tag):
        if tag != "div" or self.row is None:
            return
        self.fields = [(depth, field) for depth, field in self.fields if depth != self.depth]
        self.depth -= 1
        if not self.depth:
            self.rows.append(self.row)
            self.row = None


def selected_context(html, requested_address, purchase_type):
    address = re.search(r"init_address\(('(?:\\.|[^'\\])*')\s*,", html)
    info = re.search(r"var\s+address_info\s*=\s*", html)
    selected_type = re.search(r"var\s+delivery_info\s*=\s*\{[^}]*'purchase_type'\s*:\s*(\d+)", html)
    if not address or not info or not selected_type:
        raise ValueError("Милти не подтвердил сохранённый адрес каталога")
    selected = ast.literal_eval(address[1])
    if (normalized_address(selected) != normalized_address(requested_address)
            or int(selected_type[1]) != purchase_type):
        raise ValueError("Милти выбрал другой адрес или режим каталога")
    data, _ = json.JSONDecoder().raw_decode(html[info.end():])
    return selected, data


def parse_menu(html, context, selected, req, purchase_type, address):
    parser = MenuParser()
    parser.feed(html)
    if not parser.rows:
        raise ValueError("Не прочитан товарный каталог Милти")
    key = str(purchase_type)
    enabled = context.get("enabled_products", {}).get(key)
    current = selected.get("current_seller_products")
    if not isinstance(enabled, list) or not isinstance(current, list):
        raise ValueError("Не прочитана привязка товаров к адресному каталогу")
    allowed = {str(i) for i in enabled}
    if current:
        allowed &= {str(i) for i in current}
    # These are the explicit labels of the product popup on the same page.
    basis = "100g" if "кКал/100 г" in html and "Белки, г/100 г" in html else "unknown"
    discount = context.get("discount", {}).get(key)
    use_stock = context.get("use_remainder", {}).get(key) is True
    remainder = context.get("remainder", {}).get(key) or {}
    rows, seen = [], set()
    for raw in parser.rows:
        sid, pid = raw.get("seller_id"), raw.get("id")
        if not sid or not pid or sid not in allowed or sid in seen:
            continue
        seen.add(sid)
        if "exclude-by-default" in raw["classes"] and sid not in allowed:
            continue
        attrs = raw.get("price_attributes", {})
        regular = number(attrs.get("data-price"))
        if not regular or regular <= 0:
            continue
        product_data = selected.get("product_data", {}).get(sid, {})
        percent = number(product_data.get("discount-percent", attrs.get("data-discount-percent")))
        personal = str(product_data.get("is-discount-personal", attrs.get("data-is-discount-personal"))) == "1"
        price = regular
        if (use_stock and discount is not None and percent and 0 < percent < 100
                and selected.get("city_id") != 8 and not personal):
            # Match the public site's Math.round (Python round uses bankers' rounding).
            price = math.floor(regular * (1 - percent / 100) + 0.5)
        weight = number(raw.get("weight"))
        unit_label = clean(raw.get("weight_unit", "")).lower()
        unit = "ml" if "мл" in unit_label else "g" if re.search(r"\bг\b", unit_label) else "unknown"
        stock = number(remainder.get(sid)) if use_stock and sid in remainder else None
        nutrition = Nutrition(basis=basis,
            kcal=number(raw.get("calories")), protein=number(raw.get("proteins")),
            fat=number(raw.get("fats")), carbs=number(raw.get("carbohydrates")),
            evidence="Официальная карточка Милти: КБЖУ на 100 г; клетчатка не указана.")
        offer = Offer(id=f"{selected.get('delivery_point_id')}:{sid}", source="milti",
            catalog_product_id=pid, name=clean(raw.get("name", "") + " " + raw.get("name-note", "")),
            url=BASE + f"/#catalog_product_order_{pid}", price_rub=price,
            regular_price_rub=regular if price != regular else None, amount=weight, amount_unit=unit,
            nutrition=nutrition, fulfillment="delivery_candidate", catalog_context_verified=True,
            catalog_verified_address=address, availability="unavailable" if stock == 0 else "confirmed" if stock and stock > 0 else "unknown",
            stock=stock, evidence_urls=[BASE + "/", BASE + "/ajax.php"],
            warnings=["Каталог выбранного адреса; не цена физического магазина на Амурской 1А к2.",
                      "Остаток относится к ответу каталога. Оформление и стоимость доставки не проверяются."])
        if relevance(offer, req):
            rows.append(finalize_offer(offer))
    return rows


class Milti:
    id, name = "milti", "Милти"
    background_http = True

    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        # Fresh anonymous jar; no account, browser, orders or cart items are used.
        async with BudgetClient(base_url=BASE, timeout=25, follow_redirects=True) as client:
            response = await client.get("/")
            response.raise_for_status()

            async def call(method, **values):
                response = await client.post("/ajax.php", data={"ctrl": CTRL, "method": method, **values})
                response.raise_for_status()
                payload = response.json()
                if payload.get("error_code") != 0 or not isinstance(payload.get("response"), dict):
                    raise ValueError("Милти не подтвердил настройки каталога")
                return payload["response"]

            initial = await call("address_cart", address=req.location.address)
            types = initial.get("purchase_types") or []
            purchase_type = 3 if 3 in types else 1 if 1 in types else None
            if purchase_type is None:
                return SourceResult(source=self.id, status="unsupported_region",
                    message="Сайт не предложил адресный каталог. Это не подтверждение отсутствия товаров в физических магазинах.")
            selected = await call("set_purchase_type", purchase_type=purchase_type, purchase_subtype=0)
            if selected.get("status") != "ok" or not selected.get("city_id"):
                raise ValueError("Милти не подтвердил выбранный каталог")
            response = await client.get("/")
            response.raise_for_status()
            address, context = selected_context(response.text, req.location.address, purchase_type)
            offers = parse_menu(response.text, context, selected, req, purchase_type, address)
        return SourceResult(source=self.id, status="ok", offers=offers[:req.per_source_limit],
            truncated=len(offers) > req.per_source_limit,
            message="Прямой HTTP-каталог Милти для выбранного дома: свежие цены, вес и КБЖУ. "
                    "Режим: " + ("быстрая доставка." if purchase_type == 3 else "доставка на следующий день.")
                    + " Физический магазин рядом не сопоставлен с этим каталогом.",
            browser_evidence={"catalog_verified_address": address, "delivery_point_id": selected.get("delivery_point_id"),
                              "purchase_type": purchase_type, "matching_catalog_products": len(offers)})
