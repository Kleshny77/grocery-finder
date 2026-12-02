"""Read-only Auchan catalog; online prices never imply shelf or home delivery."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .models import DeliveryQuote, Nutrition, Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

SITE = "https://www.auchan.ru"
API = SITE + "/v1"
DELIVERY_API = SITE + "/v3"


def parse_geocoder(data,req):
    data=data.get("data") or {}
    if data.get("success") is not True or data.get("need_house") is not False:
        return None
    found=[]
    for row in data.get("suggests") or []:
        a=row.get("address") or {}
        lat,lon=number(a.get("geo_lat")),number(a.get("geo_lon"))
        if row.get("is_full") is not True or not a.get("house") or lat is None or lon is None:
            continue
        if normalized_address(a.get("address_string"))!=normalized_address(req.location.address) or distance(req.location.latitude,req.location.longitude,lat,lon)>80:
            continue
        found.append({"address":clean(a["address_string"]),"latitude":lat,"longitude":lon,"region_id":row.get("region_id")})
    return found[0] if len(found)==1 else None


def parse_delivery_router(data,geocoder):
    data=data.get("data") or {}
    delivery=data.get("delivery") or {}
    ident=delivery.get("merchant_id")
    if data.get("delivery_available") is not True or data.get("region_id")!=geocoder.get("region_id") or not str(ident).isdigit() or delivery.get("is_default") is not True:
        return None
    eta=None
    if delivery.get("delivery_starts_at"):
        try:
            at=datetime.fromisoformat(delivery["delivery_starts_at"]).astimezone(ZoneInfo("Europe/Moscow"))
            today=datetime.now(ZoneInfo("Europe/Moscow")).date()
            day="завтра, " if at.date()==today+timedelta(days=1) else "сегодня, " if at.date()==today else ""
            eta=f"Доставка не раньше {day}{at:%d.%m.%Y, %H:%M} МСК"
        except (ValueError,TypeError):
            pass
    return {**geocoder,"store_id":str(ident),"eta_text":eta,
            "free_delivery_from_rub":number(delivery.get("cost_free"))}


def parse_store(raw, req):
    lat, lon = number(raw.get("latitude")), number(raw.get("longitude"))
    ident = clean(raw.get("external_id")).lstrip("0")
    if not ident.isdigit() or lat is None or lon is None or not raw.get("address"):
        return None
    return Store(id=ident, name=clean(raw.get("name")) or "Ашан",
                 address=clean(raw["address"]), latitude=lat, longitude=lon,
                 distance_m=distance(req.location.latitude, req.location.longitude, lat, lon))


def parse_nutrition(raw):
    values, bases, evidence = {}, set(), []
    for row in raw.get("characteristics") or []:
        label, value = clean(row.get("title")).lower(), number(row.get("value"))
        if value is None or value < 0:
            continue
        basis = "100ml" if re.search(r"100\s*(?:мл|ml)", label) else "100g" if re.search(r"100\s*(?:г|g)\b", label) else None
        key = next((key for key, pat in (("protein", r"^белк"), ("fat", r"^жир"),
                         ("carbs", r"^углевод"), ("fiber", r"клетчат|пищев.*волокн")) if re.search(pat, label)), None)
        if basis and key:
            values[key] = value
            bases.add(basis)
            evidence.append(f"{label}: {value}")
    if len(bases) != 1:
        return Nutrition()
    calories = number((raw.get("energy_value") or {}).get("calories"))
    if calories is not None and calories >= 0:
        values["kcal"] = calories
        evidence.append(f"Энергетическая ценность: {calories} ккал; база из явных подписей БЖУ")
    return Nutrition(basis=next(iter(bases)), evidence="; ".join(evidence), **values)


def parse_product(raw, store, req, observed, recipient=None):
    stock = raw.get("stock") or {}
    # The list uses internal stock IDs. The detail returns selected merchant ID.
    if str(stock.get("storeId")) != store.id or not raw.get("code"):
        return None
    applied = [s for s in stock.get("shops") or [] if s.get("applied") is True]
    if len(applied) != 1 or not applied[0].get("address_string"):
        return None
    pricing = raw.get("price") or {}
    price = number(pricing.get("value"))
    if not price or price <= 0 or pricing.get("currency") != "RUB":
        return None
    per = clean(pricing.get("per")).lower()
    if per not in ("item", "kg", "l", "liter"):
        return None
    step = number(raw.get("basketStep"))
    if per == "item" and step and step != 1:
        return None
    name = clean(raw.get("title"))
    amount, unit = amount_from_name(name)
    qty = number(stock.get("qty"))
    available = "unavailable" if stock.get("not_available") is True or raw.get("active") is False or raw.get("saleActive") is False or qty == 0 else "confirmed" if qty and qty > 0 else "unknown"
    # Recipient is unselected and price has online channel, so no pickup winner.
    offer = finalize_offer(Offer(id=str(raw.get("id") or raw["code"]), source="auchan", name=name,
        url=SITE + "/product/" + raw["code"] + "/", price_rub=price,
        regular_price_rub=number((raw.get("oldPrice") or {}).get("value")),
        requires_loyalty=bool((raw.get("discount") or {}).get("is_pl_discount")),
        amount=amount, amount_unit=unit,
        price_basis="kg" if per == "kg" else "liter" if per in ("l", "liter") else "package",
        nutrition=parse_nutrition(raw), store=store, store_context_verified=True,
        fulfillment="delivery_candidate", stock=qty, availability=available,
        observed_at=observed, evidence_urls=[API + "/shops/external-list",
        API + "/catalog/product-detail?" + urlencode({"code": raw["code"], "merchantId": store.id})],
        warnings=["Проверены остатки выбранного магазина, но цена онлайн; полочная цена и доставка на домашний адрес не подтверждены."]))
    if recipient and recipient.get("store_id")==store.id:
        offer.fulfillment="delivery"
        offer.delivery_address_verified=True
        offer.delivery_verified_address=recipient["address"]
        offer.delivery_quote=DeliveryQuote(quote_context="service_conditions",quoted_at=observed,
            eta_text=recipient.get("eta_text"),free_delivery_from_rub=recipient.get("free_delivery_from_rub"))
        offer.warnings=["Дом подтверждён нативным геокодером Ашана, доставка доступна по ответу маршрутизатора и привязана к выбранному им магазину. Точная стоимость доставки и минимум корзины не подтверждены."]
    return offer if relevance(offer, req) else None


class Auchan:
    id, name = "auchan", "Ашан"

    def __init__(self, transport):
        self.t = transport

    async def recipient(self,req):
        try:
            r=await self.t.http.post(DELIVERY_API+"/address-suggest-geocode/",json={
                "geo_lat":str(req.location.latitude),"geo_lon":str(req.location.longitude)})
            r.raise_for_status()
            geocoder=parse_geocoder(r.json(),req)
            if not geocoder:
                return None
            return await self.route_recipient(geocoder)
        except Exception:
            return None

    async def route_recipient(self,geocoder):
        r=await self.t.http.post(DELIVERY_API+"/shops/delivery-methods-for-address/",json={
            "geo_lat":str(geocoder["latitude"]),"geo_lon":str(geocoder["longitude"])})
        r.raise_for_status()
        return parse_delivery_router(r.json(),geocoder)

    async def search(self, req):
        from .auchan_scanner import AuchanScanner
        from .budget import BudgetExceeded
        local_failure = False
        try:
            local = await AuchanScanner(self.t).search(req)
            if local is not None:
                return local
        except BudgetExceeded:
            raise
        except Exception:
            local_failure = True
        response = await self.t.http.get(API + "/shops/external-list")
        response.raise_for_status()
        raw = response.json()
        if not isinstance(raw, list):
            raise RuntimeError("Формат официального списка магазинов Ашана изменился.")
        stores = [s for row in raw if isinstance(row, dict) if (s := parse_store(row, req))]
        stores.sort(key=lambda s: s.distance_m)
        recipient=await self.recipient(req)
        delivery_store=next((s for s in stores if recipient and s.id==recipient["store_id"]),None)
        if not delivery_store:
            recipient=None
        selected = [delivery_store] if delivery_store else ([s for s in stores if s.distance_m <= req.location.radius_m] or stores[:1])
        if not selected:
            return SourceResult(source=self.id, status="partial", message="Ашан не вернул проверяемые магазины.")
        offers, errors, missing, total = [], 0, 0, 0
        sem = asyncio.Semaphore(4)

        async def detail(row, store):
            nonlocal errors, missing
            async with sem:
                try:
                    r = await self.t.http.get(API + "/catalog/product-detail", params={"code": row["code"], "merchantId": store.id})
                    r.raise_for_status()
                    offer = parse_product(r.json(), store, req, now(), recipient=recipient)
                    if offer is None:
                        missing += 1
                    return offer
                except Exception:
                    errors += 1
                    return None

        for store in selected:
            r = await self.t.http.post(API + "/search", params={"merchantId": store.id}, json={"query": req.query})
            r.raise_for_status()
            data = r.json()
            groups = data.get("items")
            if not isinstance(groups, list):
                raise RuntimeError("Формат поиска Ашана изменился.")
            rows = [p for group in groups if isinstance(group, dict) for p in group.get("products", []) if isinstance(p, dict)]
            total += len(rows)
            found = await asyncio.gather(*(detail(p, store) for p in rows[:req.per_source_limit]))
            offers.extend(o for o in found if o is not None)
        if recipient:
            try:
                after=await self.route_recipient(recipient)
            except Exception:
                after=None
            if after!=recipient:
                recipient=None
                for offer in offers:
                    offer.fulfillment="delivery_candidate"
                    offer.delivery_address_verified=False
                    offer.delivery_verified_address=None
                    offer.delivery_quote=None
                    offer.warnings=["Маршрутизатор доставки Ашана изменил контекст во время поиска; доставка к дому требует повторной проверки."]
        note = ("Нативный Ашан подтвердил дом и координаты, доступность доставки и обслуживающий магазин; цена и остаток каждой карточки проверены именно для выбранного маршрутизатором магазина. Стоимость доставки и минимум корзины неизвестны."
                if recipient else "Актуальные онлайн-цены и остатки конкретного магазина Ашана; доставка на адрес и полочная цена не подтверждены.")
        if not recipient and selected[0].distance_m > req.location.radius_m:
            note += " По официальному списку магазинов в заданном радиусе нет."
        if errors or missing:
            note += f" Карточки без проверяемого контекста/ответа пропущены: {errors + missing}."
        if local_failure:
            note += " Сканер цен физических филиалов не ответил; эти онлайн-цены его не заменяют."
        return SourceResult(source=self.id, status="ok" if recipient and not errors and not missing else "partial", offers=offers, stores=selected,
                            truncated=total > req.per_source_limit * len(selected) or bool(errors), message=note)
