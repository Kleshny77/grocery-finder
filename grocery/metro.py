"""Current METRO public native APIs (store locator + Supergraph), read-only.

The old products-api/graph endpoint is not used. Delivery to the recipient is
not inferred from a shop's market_courier capability; Kuper is a separate channel.
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin

from .models import DeliveryQuote, Nutrition, Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance
from .transport import NeedsLogin

SITE = "https://online.metro-cc.ru"
GRAPH = "https://supergraph.metro-cc.ru/graphql"
SEARCH = """query GrocerySearch($store:Int!,$text:String!,$size:Int!){
 search(text:$text){products(storeId:$store,from:0,size:$size,
 fieldFilters:[{field:"main_article",value:"0"}]){total products{
 id article name url attributes{name text} packing{size type}
 stocks{value text scale eshop_availability
 prices{price old_price offline{price old_price type}}
 prices_per_unit{price old_price offline{price old_price type}}}
 }}}}"""

# Only the selected public building and service scope leave the browser. Never
# return buyer/account fields, comments, apartment/entrance or cookie values.
READ_CONTEXT = r"""() => {
 const s=window.$nuxt?.$store?.state,o=s?.order,b=o?.buyer||{};
 const safe=x=>{
  if(typeof x!=='string')return null;
  const value=x.split(/(?:,\s*|\s+)(?:кв(?:артира)?\.?\s*[:№]?\s*\d|подъезд\s*[:№]?\s*\d|этаж\s*[:№]?\s*\d|домофон)/i)[0].trim();
  return /квартира|подъезд|этаж|домофон|кв\s*[.:№]/i.test(value)?null:value;
 };
 const header=document.querySelector('.header-common__address-button')?.innerText||'';
 return {store_id:s?.tradecenter?.id,receipt_type:o?.receiptType,order_type:o?.orderType,
 is_auth:s?.user?.isAuth,
 address:safe(b.address),header_address:safe(header.replace(/^Доставка:\s*/,'')),
 header_delivery:/^Доставка:/.test(header),coordinates:Array.isArray(b.geoCoords)?b.geoCoords.slice(0,2):null,
 logistic_finished:o?.isFinishedRequestDeliveryLogistic===true,
 logistic_code:o?.deliveryLogistic?.code,logistic_title:o?.deliveryLogistic?.title};
}"""


def delivery_context(raw, req):
    """Validate retailer readback, never coordinates/address copied from input."""
    if not isinstance(raw,dict) or raw.get("receipt_type")!="DELIVERY" or raw.get("order_type")!="b2c" or raw.get("header_delivery") is not True:
        return None
    requested=normalized_address(req.location.address)
    if not requested or any(normalized_address(raw.get(k))!=requested for k in ("address","header_address")):
        return None
    coords=raw.get("coordinates")
    if not isinstance(coords,list) or len(coords)!=2:
        return None
    lat,lon=number(coords[0]),number(coords[1])
    if lat is None or lon is None or distance(req.location.latitude,req.location.longitude,lat,lon)>80:
        return None
    ident=raw.get("store_id")
    # min_order is the live-observed native service state at this building.
    # Unknown/error codes are not interpreted as positive delivery coverage.
    if not str(ident).isdigit() or raw.get("logistic_finished") is not True or raw.get("logistic_code")!="min_order":
        return None
    title=clean(raw.get("logistic_title"))
    match=re.search(r"заказ\s+от\s+([\d\s.,]+)\s*(?:₽|руб)",title,re.I)
    minimum=number(match[1]) if match else None
    return {"store_id":str(ident),"address":clean(raw["address"]),"coordinates":[lat,lon],
            "minimum_order_rub":minimum,"conditions":title}


def parse_nutrition(attributes) -> Nutrition:
    rows = [(clean(a.get("name")).lower(), clean(a.get("text"))) for a in attributes or [] if isinstance(a, dict)]
    bases, values, evidence = set(), {}, []
    for label, value in rows:
        nutrition_label = re.search(r"энергет|^белк|^жир|^углевод|клетчат|пищев.*волокн", label)
        if nutrition_label:
            if re.search(r"100\s*(?:мл|ml)\b", label):
                bases.add("100ml")
            elif re.search(r"100\s*(?:г(?:рамм(?:ах|ов|а)?)?|гр|g)\b", label):
                bases.add("100g")
        if "энергет" in label and "ккал" in label:
            parsed = number(value)
            if parsed is not None and parsed >= 0:
                values["kcal"] = parsed
                evidence.append(f"{label}: {value}")
        for key, pattern in (("protein", r"^белк"), ("fat", r"^жир[ыо, ]"),
                             ("carbs", r"^углевод"), ("fiber", r"клетчат|пищев.*волокн")):
            if re.search(pattern, label):
                parsed = number(value)
                if parsed is not None and parsed >= 0:
                    values[key] = parsed
                    evidence.append(f"{label}: {value}")
    basis = next(iter(bases)) if len(bases) == 1 else "unknown"
    if len(bases) > 1:
        evidence.append("В этикетке разные базы 100 г и 100 мл; пересчёт без плотности не выполняется")
    return Nutrition(basis=basis, evidence="; ".join(evidence) or None, **values)


def parse_store(raw, req) -> Store | None:
    coords = raw.get("coordinates") or {}
    lat, lon = number(coords.get("latitude")), number(coords.get("longitude"))
    # id is a directory row ID. GraphQL requires the separate store_id.
    store_id = raw.get("store_id")
    if store_id is None or lat is None or lon is None or not raw.get("address"):
        return None
    return Store(id=str(store_id), name="METRO", address=clean(raw["address"]),
                 latitude=lat, longitude=lon,
                 distance_m=distance(req.location.latitude, req.location.longitude, lat, lon))


def parse_product(raw, store, req, *, pickup, observed):
    stocks = raw.get("stocks") or []
    if len(stocks) != 1 or not isinstance(stocks[0], dict):
        return None
    stock = stocks[0]
    prices, unit_prices = stock.get("prices") or {}, stock.get("prices_per_unit") or {}
    pricing = prices.get("offline") if pickup else prices
    per_unit = unit_prices.get("offline") if pickup else unit_prices
    if not isinstance(pricing, dict):
        return None
    packing = raw.get("packing") or {}
    packing_kind = clean(packing.get("type")).lower()
    packing_count = number(packing.get("size"))
    if packing_kind in ("шт", "шт.", "piece") and packing_count and packing_count > 1:
        # Mandatory wholesale packs need a separate purchase-quantity model.
        # A one-piece label must not silently become the whole-pack denominator.
        return None
    basis = "package"
    if packing_kind in ("кг", "л"):
        if not isinstance(per_unit, dict) or not number(per_unit.get("price")):
            return None
        pricing = per_unit
        basis = "kg" if packing_kind == "кг" else "liter"
    elif packing_kind not in ("", "шт", "шт.", "piece"):
        return None
    price = number(pricing.get("price"))
    if price is None or price <= 0 or not raw.get("id"):
        return None
    name = clean(raw.get("name"))
    amount, unit = amount_from_name(name)
    quantity = number(stock.get("value"))
    availability = "confirmed" if quantity is not None and quantity > 0 else "unavailable" if quantity == 0 else "unknown"
    if not pickup and quantity is None and stock.get("eshop_availability") is True:
        availability = "confirmed"
    if not pickup and stock.get("eshop_availability") is False:
        availability = "unavailable"
    price_type = clean(pricing.get("type")).lower()
    offer = finalize_offer(Offer(id=str(raw["id"]), source="metro", name=name,
        url=urljoin(SITE, raw.get("url") or "/"), price_rub=price,
        regular_price_rub=number(pricing.get("old_price")), requires_loyalty=bool(re.search(r"card|карт", price_type)),
        price_audience="personal" if re.search(r"personal|target", price_type) else "public",
        amount=amount, amount_unit=unit, price_basis=basis, store=store,
        store_context_verified=True, fulfillment="pickup" if pickup else "delivery_candidate",
        stock=quantity, availability=availability, nutrition=parse_nutrition(raw.get("attributes")),
        observed_at=observed, evidence_urls=[SITE + "/", GRAPH],
        warnings=[] if pickup else ["Цена и остаток относятся к выбранному ТЦ METRO; доставка на домашний адрес не подтверждена. Розничная доставка через Купер проверяется отдельно."]))
    return offer if relevance(offer, req) else None


class Metro:
    id, name = "metro", "METRO"

    def __init__(self, transport):
        self.t = transport

    async def current_delivery(self, req, *, choose=False):
        if not getattr(self.t,"browser_enabled",False):
            return None
        try:
            page=await self.t.page(self.id)
            try:
                await page.wait_for_function("() => window.$nuxt?.$store?.state?.user?.isCheckingAuthorization === false",timeout=7000)
            except Exception:
                pass
            raw=await page.evaluate(READ_CONTEXT)
            scope=delivery_context(raw,req)
            if scope or not choose or raw.get("is_auth") is not False:
                return scope
            # An anonymous delivery-scope choice updates only the session. Do
            # not add/edit saved account addresses, products, carts or orders.
            async def activate(locator):
                # Use the displayed native control's handler. Animated banners
                # can prevent Playwright's position-stability mouse check even
                # though the control is visible and usable.
                await locator.wait_for(state='visible',timeout=10000)
                await locator.click(force=True,timeout=10000)
            await activate(page.locator('.header-common__address-button'))
            modal=page.locator('.modal-delivery')
            await activate(modal.locator('.delivery__tab').first)
            await activate(modal.locator('.multiselect__tags'))
            await modal.locator('input').fill(req.location.address,timeout=5000)
            options=modal.locator('.multiselect__element .multiselect__option')
            await options.first.wait_for(state='visible',timeout=10000)
            titles=await options.all_inner_texts()
            exact=[i for i,title in enumerate(titles) if normalized_address(title)==normalized_address(req.location.address)]
            if len(exact)!=1:
                return None
            await activate(options.nth(exact[0]))
            await activate(modal.locator('.delivery__btn-apply'))
            await page.wait_for_function("() => window.$nuxt?.$store?.state?.order?.isFinishedRequestDeliveryLogistic === true && !!window.$nuxt.$store.state.order.buyer?.address",timeout=12000)
            return delivery_context(await page.evaluate(READ_CONTEXT),req)
        except Exception:
            return None

    async def search(self, req):
        delivery=await self.current_delivery(req,choose=True)
        homepage = await self.t.http.get(SITE + "/")
        homepage.raise_for_status()
        # This is the application's public routing key, embedded in every page.
        # It is used locally and never included in comparison output or logs.
        key = re.search(r'API_KEY:"([A-Za-z0-9]+)"', homepage.text)
        if key is None:
            raise NeedsLogin("Откройте METRO и завершите проверку сайта; каталог не загрузился.")
        response = await self.t.http.get("https://api.metro-cc.ru/api/v1/" + key[1] + "/tradecenters",
                                         params={"dark_stores": 1})
        response.raise_for_status()
        raw = response.json()
        raw_stores = raw.get("data") if isinstance(raw, dict) else None
        if not isinstance(raw_stores, list):
            raise RuntimeError("Формат списка торговых центров METRO изменился.")
        stores = [s for r in raw_stores if isinstance(r, dict) and not r.get("dark_store")
                  if (s := parse_store(r, req)) is not None]
        stores.sort(key=lambda s: s.distance_m)
        local = [s for s in stores if s.distance_m <= req.location.radius_m]
        delivery_store=next((s for s in stores if delivery and s.id==delivery["store_id"]),None)
        scopes=[(s,True,None) for s in local]
        if delivery_store:
            scopes.append((delivery_store,False,delivery))
        if not scopes:
            scopes=[(s,False,None) for s in stores[:1]]
        selected=list({s.id:s for s,_,_ in scopes}.values())
        if not selected:
            return SourceResult(source=self.id, status="partial", message="METRO не вернул проверяемые магазины рядом с адресом.")
        errors, offers, total, skipped = [], [], 0, 0
        semaphore = asyncio.Semaphore(3)
        async def read(store,pickup,recipient):
            async with semaphore:
                try:
                    response = await self.t.http.post(GRAPH,
                        headers={"x-store-id": store.id, "Origin": SITE},
                        json={"query": SEARCH, "variables": {"store": int(store.id), "text": req.query, "size": req.per_source_limit}})
                    response.raise_for_status()
                    data = response.json()
                    if data.get("errors"):
                        raise RuntimeError("GraphQL schema error")
                    result = data["data"]["search"]["products"]
                    observed = now()
                    found = [parse_product(p, store, req, pickup=pickup, observed=observed) for p in result["products"]]
                    if recipient:
                        for offer in found:
                            if offer is None:
                                continue
                            offer.fulfillment="delivery"
                            offer.delivery_address_verified=True
                            offer.delivery_verified_address=recipient["address"]
                            offer.minimum_order_rub=recipient["minimum_order_rub"]
                            offer.delivery_quote=DeliveryQuote(quote_context="service_conditions",quoted_at=observed)
                            offer.warnings=["Адрес доставки и ТЦ подтверждены нативным METRO. Условие сервиса: "+recipient["conditions"]+". Стоимость доставки к этой покупке не рассчитана; бесплатная доставка не предполагается."]
                    return found, int(result.get("total") or 0)
                except Exception:
                    errors.append(store.id)
                    return [], 0
        results = await asyncio.gather(*(read(*scope) for scope in scopes))
        for found, count in results:
            offers.extend(o for o in found if o is not None)
            skipped += sum(o is None for o in found)
            total += count
        if delivery_store:
            after=await self.current_delivery(req)
            if after!=delivery:
                for offer in offers:
                    if offer.fulfillment=="delivery":
                        offer.fulfillment="delivery_candidate"
                        offer.delivery_address_verified=False
                        offer.delivery_verified_address=None
                        offer.minimum_order_rub=None
                        offer.delivery_quote=None
                        offer.warnings=["Во время поиска изменился адресный контекст METRO; доставка на домашний адрес не подтверждена."]
                delivery_store=None
        note = "Проверены цены и остатки конкретных ТЦ METRO через текущий Supergraph API."
        if delivery_store:
            note+=" Нативный METRO подтвердил выбранный дом, координаты, режим доставки и обслуживающий ТЦ; стоимость доставки к покупке неизвестна."
        elif not local:
            note += " ТЦ в радиусе нет; доставка по адресу через Купер требует отдельного подтверждения."
        if skipped:
            note += " Нерелевантные товары и упаковки с непроверенной базой цены пропущены."
        if errors:
            note += f" Не ответили ТЦ: {len(errors)}."
        return SourceResult(source=self.id, status="partial" if errors or not (local or delivery_store) or skipped else "ok",
                            offers=offers, stores=selected, message=note,
                            read_method="native_browser" if delivery_store else "api",
                            truncated=bool(errors or total > req.per_source_limit * len(scopes)))
