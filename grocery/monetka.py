"""Limited native integration catalog for explicit MM (Monetka) hubs.

MM is the retailer's own shop-type code. A hub may expose only part of a store's
assortment. A successful empty catalog is never called no delivery or no stock.
"""
from __future__ import annotations

import asyncio
from urllib.parse import urlencode

import httpx

from .budget import BudgetExceeded
from .models import Nutrition, Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import relevance

API = "https://integration.api.lenta.com"
BRAND = "mntk"
HEADERS = {"X-Retail-Brand": BRAND}


def parse_product(raw, store, req, observed):
    if str(raw.get("storeId")) != store.id:
        return None
    if raw.get("isWeight") is True or (raw.get("features") or {}).get("isWeight") is True:
        # isWeight describes the stock/product type, not a proven denominator
        # for prices.price (kg, 100 g or a purchase step). Do not invent one.
        return None
    prices = raw.get("prices") or {}
    price = number(prices.get("price"))
    if price is None or price <= 0 or raw.get("id") is None:
        return None
    name = clean(raw.get("name"))
    amount, unit = amount_from_name(name)
    qty = number(raw.get("count"))
    unavailable = (raw.get("features") or {}).get("isBlockedForSale") is True or qty == 0
    offer = finalize_offer(Offer(id=str(raw["id"]), catalog_product_id=str(raw["id"]), source="monetka", name=name,
        url=f"https://monetka.ru/product/{raw.get('slug', '')}-{raw['id']}/",
        price_rub=price / 100,
        regular_price_rub=(number(prices.get("priceRegular")) or price) / 100,
        requires_loyalty=bool(prices.get("isLoyaltyCardPrice")), amount=amount,
        amount_unit=unit, price_basis="package",
        store=store, store_context_verified=True, price_context_method="monetka_native_mm_hub_store_id", stock=qty,
        availability="unavailable" if unavailable else "confirmed" if qty and qty > 0 else "unknown",
        fulfillment="delivery_candidate", nutrition=Nutrition(), observed_at=observed,
        evidence_urls=[API + "/catalog/v1/items?" + urlencode({"stores":store.id,"channel":"lo","retailBrand":BRAND,"query":req.query})],
        warnings=["Ограниченная нативная витрина выбранного магазина Монетка; полный каталог и доставка на домашний адрес не подтверждены.",
                  "КБЖУ в ответе этой витрины отсутствуют."]))
    return offer if relevance(offer, req) else None


class Monetka:
    id, name = "monetka", "Монетка"

    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        # Read fresh directories; do not copy lo/other-brand hubs into Monetka.
        a, b = await asyncio.gather(
            self.t.http.get(API + "/v1/stores", headers=HEADERS),
            self.t.http.get(API + "/v1/stores/nearest/hub", params={"latitude":req.location.latitude,
                "longitude":req.location.longitude,"retailBrand":BRAND}, headers=HEADERS))
        a.raise_for_status(); b.raise_for_status()
        raw_stores, hubs = a.json().get("stores"), b.json().get("hubs")
        if not isinstance(raw_stores,list) or not isinstance(hubs,list):
            raise RuntimeError("Формат списка магазинов Монетки изменился.")
        aliases = {str(s.get("id")).lstrip("0"):s for s in raw_stores if s.get("type") == "MM"}
        physical_nearby = 0
        for raw in aliases.values():
            lat, lon = number(raw.get("lat")), number(raw.get("long"))
            if lat is not None and lon is not None:
                physical_nearby += distance(req.location.latitude, req.location.longitude, lat, lon) <= req.location.radius_m
        pairs = []
        seen_hubs = set()
        for hub in hubs:
            if hub.get("shopType") != "MM":
                continue
            raw = aliases.get(str(hub.get("aliasId")).lstrip("0"))
            if not raw:
                continue
            lat,lon = number(raw.get("lat")),number(raw.get("long"))
            if lat is None or lon is None or hub.get("id") is None or str(hub["id"]) in seen_hubs:
                continue
            seen_hubs.add(str(hub["id"]))
            store = Store(id=str(hub["id"]),name=self.name,address=clean(hub.get("address")),
                latitude=lat,longitude=lon,distance_m=distance(req.location.latitude,req.location.longitude,lat,lon))
            pairs.append(store)
        pairs.sort(key=lambda s:s.distance_m)
        nearby_hubs = [s for s in pairs if s.distance_m <= req.location.radius_m]
        selected = nearby_hubs or pairs[:1]
        locator = {"physical_mm_count":len(aliases), "physical_mm_nearby":physical_nearby,
                   "matched_mm_hubs":len(pairs), "nearby_matched_mm_hubs":len(nearby_hubs)}
        evidence = {"locator":locator, "catalog_channel":"monetka_mm_hub",
                    "selection_scope":"nearby_hubs" if nearby_hubs else "out_of_radius_reference" if selected else "no_mapped_hub"}
        if not selected:
            return SourceResult(source=self.id, status="partial", read_method="access_check", truncated=True,
                error_code="no_mapped_mm_hub", browser_evidence=evidence,
                message="Справочник прочитан, сопоставленные хабы Монетки отсутствуют в ответе. Адресный каталог не подтверждён.")
        offers, branches = [], []
        stop_reason = None
        for store in selected:
            branch = {"store_id":store.id, "address":store.address, "distance_m":store.distance_m}
            branches.append(branch)
            if stop_reason:
                branch.update(state="not_checked", reason=stop_reason)
                continue
            try:
                r = await self.t.http.get(API + "/catalog/v1/items",params={"stores":store.id,
                    "channel":"lo","retailBrand":BRAND,"query":req.query,"limit":req.per_source_limit}, headers=HEADERS)
                r.raise_for_status()
                data = r.json()
                rows = data.get("items") if isinstance(data, dict) else None
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    raise ValueError("Формат нативной витрины Монетки изменился")
            except BudgetExceeded:
                stop_reason = "request_budget"
                branch.update(state="not_checked", reason=stop_reason)
                continue
            except (httpx.HTTPError, ValueError):
                stop_reason = "hub_read_failed"
                branch.update(state="unavailable", reason=stop_reason)
                continue
            observed = now()
            scoped = [row for row in rows if str(row.get("storeId")) == store.id]
            matched = [o for row in scoped if (o := parse_product(row,store,req,observed)) is not None]
            offers.extend(matched)
            total = number(data.get("total"))
            state = ("offers" if matched else "no_matches" if scoped else
                     "store_context_unverified" if rows else "empty_feed" if total == 0 else "unavailable")
            branch.update(state=state, returned_rows=len(rows), scoped_rows=len(scoped),
                          reported_total=int(total) if total is not None and total >= 0 and total.is_integer() else None,
                          observed_at=observed)
        evidence.update(branches=branches, stop_reason=stop_reason)
        note = "Проверена ограниченная нативная витрина хаба MM (Монетка). Полный каталог и доставка на выбранный дом не подтверждены."
        if not offers:
            note += " Витрина не вернула подходящие предложения. Это не означает, что в магазине нет товара."
        if selected[0].distance_m > req.location.radius_m:
            note += " Проверяемый магазин находится за пределами заданного радиуса."
        return SourceResult(source=self.id, status="partial", offers=offers, stores=selected,
            read_method="api" if any(b.get("scoped_rows") for b in branches) else "access_check",
            error_code=stop_reason or ("empty_mm_hub_feed" if all(b["state"] == "empty_feed" for b in branches) else None),
            message=note, truncated=True, browser_evidence=evidence)
