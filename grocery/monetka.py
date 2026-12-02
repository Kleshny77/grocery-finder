"""Limited native integration catalog for explicit MM (Monetka) hubs.

MM is the retailer's own shop-type code. A hub may expose only part of a store's
assortment. A successful empty catalog is never called no delivery or no stock.
"""
from __future__ import annotations

import asyncio
from urllib.parse import urlencode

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
    offer = finalize_offer(Offer(id=str(raw["id"]), source="monetka", name=name,
        url=f"https://monetka.ru/product/{raw.get('slug', '')}-{raw['id']}/",
        price_rub=price / 100,
        regular_price_rub=(number(prices.get("priceRegular")) or price) / 100,
        requires_loyalty=bool(prices.get("isLoyaltyCardPrice")), amount=amount,
        amount_unit=unit, price_basis="package",
        store=store, store_context_verified=True, stock=qty,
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
        pairs = []
        for hub in hubs:
            if hub.get("shopType") != "MM":
                continue
            raw = aliases.get(str(hub.get("aliasId")).lstrip("0"))
            if not raw:
                continue
            lat,lon = number(raw.get("lat")),number(raw.get("long"))
            if lat is None or lon is None or hub.get("id") is None:
                continue
            store = Store(id=str(hub["id"]),name=self.name,address=clean(hub.get("address")),
                latitude=lat,longitude=lon,distance_m=distance(req.location.latitude,req.location.longitude,lat,lon))
            pairs.append(store)
        pairs.sort(key=lambda s:s.distance_m)
        selected = [s for s in pairs if s.distance_m <= req.location.radius_m] or pairs[:1]
        if not selected:
            return SourceResult(source=self.id,status="partial",message="Нативный каталог не вернул хаб Монетки для проверки. Это не подтверждение отсутствия доставки по адресу.")
        offers,total = [],0
        for store in selected:
            r = await self.t.http.get(API + "/catalog/v1/items",params={"stores":store.id,
                "channel":"lo","retailBrand":BRAND,"query":req.query,"limit":req.per_source_limit}, headers=HEADERS)
            r.raise_for_status()
            data = r.json()
            if not isinstance(data.get("items"),list):
                raise RuntimeError("Формат нативной витрины Монетки изменился.")
            observed = now()
            total += int(data.get("total") or 0)
            offers.extend(o for p in data["items"] if (o := parse_product(p,store,req,observed)) is not None)
        note = "Проверена ограниченная нативная витрина хаба MM (Монетка); полный каталог и доставка на выбранный дом не подтверждены."
        if not offers:
            note += " Витрина не вернула подходящие предложения. Это не означает, что в магазине нет товара."
        if selected[0].distance_m > req.location.radius_m:
            note += " Проверяемый магазин находится за пределами заданного радиуса."
        return SourceResult(source=self.id,status="partial",offers=offers,stores=selected,
            message=note,truncated=total > req.per_source_limit * len(selected))
