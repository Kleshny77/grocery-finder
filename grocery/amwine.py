"""Anonymous, branch-specific catalog; search index finds URLs, product pages price them."""
from __future__ import annotations

import ast
import json
import re
from urllib.parse import urljoin, urlparse

import httpx
from .budget import BudgetClient, BudgetExceeded

from .models import Offer, SourceResult, Store
from .normalize import amount_from_name, clean, distance, finalize_offer, number, nutrition_from_text
from .ranking import relevance

BASE = "https://amwine.ru"
SELECTOR = BASE + "/local/components/adinadin/shop.select/ajax_call.php?show_all=Y"


class _LiteralNames(ast.NodeTransformer):
    def visit_Name(self, node):
        if node.id not in {"null", "true", "false"}:
            raise ValueError("Unexpected shop literal")
        return ast.copy_location(ast.Constant({"null": None, "true": True, "false": False}[node.id]), node)


def shops_from_html(html):
    match = re.search(r"window\.Adinadin\.shops = (\[.*?\]);\s", html, re.S)
    if not match:
        raise ValueError("Официальный список магазинов не прочитан")
    # Parse data only. Never execute JavaScript supplied by the site.
    return ast.literal_eval(_LiteralNames().visit(ast.parse(match[1], mode="eval")))


def selected_shop(html):
    match = re.search(r'<script[^>]+id="app-address-picker-data"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        raise ValueError("Выбранный магазин не подтверждён")
    return json.loads(match[1])["currentShop"]


def product_from_html(html):
    for text in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("@type") == "Product":
            return row
    raise ValueError("Карточка не содержит цену товара")


class Amwine:
    id, name = "amwine", "Ароматный мир"
    background_http = True

    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        stores, offers, failures = [], [], []
        async with BudgetClient(timeout=12, follow_redirects=True) as locator:
            response = await locator.get(SELECTOR)
            response.raise_for_status()
            rows = shops_from_html(response.text)
        for row in rows:
            try:
                lat, lon = float(row["LAT"]), float(row["LON"])
                dist = distance(req.location.latitude, req.location.longitude, lat, lon)
            except (KeyError, ValueError, TypeError):
                continue
            if row.get("ACTIVE") == "Y" and dist <= req.location.radius_m:
                stores.append((Store(id=row["XML_ID"], name=self.name, address=clean(row["NAME"]),
                    latitude=lat, longitude=lon, distance_m=dist), row["ID"]))
        stores.sort(key=lambda pair: pair[0].distance_m)
        branches = []
        stop_reason = None
        # Each shop has a separate anonymous cookie jar. Never change the user's session.
        for store, internal_id in stores:
            if stop_reason:
                branches.append(dict(store_id=store.id, address=store.address, state="not_checked", reason=stop_reason))
                continue
            count, checked, stale = 0, 0, 0
            try:
                async with BudgetClient(timeout=12, follow_redirects=True) as client:
                    response = await client.post(BASE + "/local/templates/design2025/ajax/shop/remember.php",
                                                 data={"id": store.id})
                    response.raise_for_status()
                    response = await client.get(BASE + "/")
                    response.raise_for_status()
                    selected = selected_shop(response.text)
                    if str(selected.get("ID")) != internal_id or str(selected.get("XML_ID")) != store.id:
                        raise ValueError("Сайт выбрал другой магазин")
                    # Public site configuration, not a credential belonging to the user.
                    key = re.search(r'"diginetica":\{"apiKey":"([A-Za-z0-9]+)"', response.text)
                    if not key:
                        raise ValueError("Настройки поиска изменились")
                    search = await client.get("https://autocomplete.diginetica.net/autocomplete", params={
                        "st": req.query, "apiKey": key[1], "strategy": "advanced_xname,zero_queries",
                        "productsSize": min(req.per_source_limit, 20), "regionId": store.id,
                        "forIs": "true", "showUnavailable": "false", "withSku": "true"},
                        headers={"Referer": BASE + "/"})
                    search.raise_for_status()
                    candidates = search.json().get("products")
                    if not isinstance(candidates, list):
                        raise ValueError("Поиск не вернул список товаров")
                    seen = set()
                    for candidate in candidates:
                        if candidate.get("available") is False:
                            continue
                        if checked >= min(req.per_source_limit, 6):
                            break
                        url = urljoin(BASE, candidate.get("link_url", ""))
                        path = urlparse(url)
                        if path.scheme != "https" or path.hostname != "amwine.ru" or not path.path.startswith("/catalog/"):
                            continue
                        article = (candidate.get("attributes", {}).get("article") or [""])[0]
                        key = (path.path, str(article))
                        if key in seen:
                            continue
                        seen.add(key)
                        checked += 1
                        page = await client.get(url)
                        if page.status_code in {404, 410}:
                            stale += 1
                            continue
                        page.raise_for_status()
                        current = selected_shop(page.text)
                        if str(current.get("XML_ID")) != store.id or str(current.get("ID")) != internal_id:
                            raise ValueError("Контекст магазина изменился при чтении цены")
                        product = product_from_html(page.text)
                        if not article or str(product.get("sku")) != str(article):
                            raise ValueError("Карточка не соответствует найденному товару")
                        price = product.get("offers") or {}
                        amount, unit = amount_from_name(product.get("name", ""))
                        value = number(price.get("price"))
                        if price.get("priceCurrency") != "RUB" or not value or value <= 0:
                            continue
                        # Schema InStock is not a guaranteed physical count at the branch.
                        unavailable = str(price.get("availability", "")).endswith("OutOfStock")
                        notes = ["Цена свежей карточки выбранного магазина; физический остаток неизвестен.",
                                 "Поисковые подсказки ограничены; перечень не является полным ассортиментом сети."]
                        o = Offer(id=f"{store.id}:{candidate['id']}", catalog_product_id=str(candidate["id"]),
                            source=self.id, name=clean(product["name"]), url=url, price_rub=value,
                            amount=amount, amount_unit=unit, store=store, store_context_verified=True,
                            catalog_context_verified=True, fulfillment="pickup",
                            availability="unavailable" if unavailable else "unknown",
                            metrics={"catalog_read":{"scope":"branch_product_card", "retailer_article":str(article)}},
                            nutrition=nutrition_from_text(""), evidence_urls=[SELECTOR, url], warnings=notes)
                        if relevance(o, req):
                            offers.append(finalize_offer(o))
                            count += 1
                branches.append(dict(store_id=store.id, address=store.address,
                                     state="offers" if count else "unavailable" if stale else "no_matches",
                                     offers=count, checked_cards=checked, stale_cards=stale, candidate_rows=len(candidates)))
            except BudgetExceeded:
                stop_reason = "request_budget"
                branches.append(dict(store_id=store.id, address=store.address, state="offers" if count else "not_checked",
                                     offers=count, checked_cards=checked, stale_cards=stale, reason=stop_reason))
            except (ValueError, KeyError, TypeError, httpx.HTTPError):
                # A failed branch cannot silently become an empty assortment.
                failures.append(store.address)
                branches.append({"store_id": store.id, "address": store.address, "state": "unavailable", "offers": count})
        return SourceResult(source=self.id, status="partial" if offers or not failures else "error",
            error_code=stop_reason, offers=offers, stores=[s for s, _ in stores], truncated=True,
            read_method="access_check" if stop_reason and all(b["state"] == "not_checked" for b in branches) else "api",
            message="Каталог конкретных магазинов: поиск на сайте и свежая цена каждой возвращённой карточки. "
                "До шести подходящих карточек на магазин. КБЖУ на этих страницах не обнаружены."
                + (" Не прочитаны: " + "; ".join(failures) if failures else ""),
            browser_evidence={"branches": branches, "stop_reason": stop_reason,
                              "scanned_store_count": sum(b["state"] != "not_checked" for b in branches)})
