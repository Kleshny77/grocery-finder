from __future__ import annotations

import asyncio
from urllib.parse import quote

from .models import DeliveryQuote, Nutrition, Offer, SearchRequest, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance
from .transport import NeedsLogin


BASE = "https://lavka.yandex.ru"
SEARCH_URL = BASE + "/api/v1/providers/search/v3/lavka"
DETAIL_URL = BASE + "/api/v1/providers/v1/product"

WAIT_NATIVE_INIT = r"""() => {
 const token=window.__PAGE_PROPS__?.authProxyCsrfToken;
 if(typeof token!=='string' || !token) return false;
 return (document.cookie || '').split(';').some(entry => {
   const separator=entry.indexOf('=');
   if(separator<0 || entry.slice(0,separator).trim()!=='lavka__auth-proxy-ct') return false;
   try {return decodeURIComponent(entry.slice(separator+1))===token} catch {return false}
 });
}"""

# Only these building-level values leave the page. Flat, entrance, comments,
# cookies and both CSRF tokens remain inside the dedicated browser session.
READ_CONTEXT = r"""() => {
 const read = id => {try {return JSON.parse(document.getElementById(id)?.textContent || '{}')} catch {return {}}};
 const state = read('storedehydratedstate-data');
 const address = state.currentAddress || {};
 const location = state.depotLocation?.locationArr;
 // The official storage getter uses content?.depotType ?? 'regular'. A normal
 // home Lavka session may omit this default from its serialized storage.
 const depotType = state.storage?.depotType ?? 'regular';
 const queries = read('__react_query_state__-data').queries || [];
 const validInfo=info=>info && typeof info==='object' && !Array.isArray(info) &&
   ['string','number'].includes(typeof info.depotId) && String(info.depotId).trim()!=='' &&
   typeof info.currency==='string' && info.currency.trim()!=='' &&
   typeof info.depotAddress==='string' && info.depotAddress.trim()!=='' &&
   typeof info.isOpen==='boolean';
 const match = queries.find(q => {
   const k=q.queryKey;
   return Array.isArray(k) && k[0]==='CommonServiceInfo' && k[1]===depotType &&
     Array.isArray(location) && k[2]===location[0] && k[3]===location[1] && validInfo(q.state?.data);
 });
 // pageData.serviceInfo has no mode/position key of its own and must not be
 // borrowed from a different active store when the keyed service is absent.
 // An initializing query can contain a truthy placeholder or response wrapper.
 // It must not hide the complete service snapshot bound to this same mode.
 const info = match ? match.state.data : state.serviceInfo?.[depotType] || {};
 const pricing = info.pricingConditions || {};
 const conditions = info.deliveryConditions || [];
 const free = conditions.find(x => x.type==='delivery' && x.isFreeDeliveryStep===true && typeof x.thresholdValue==='number');
 return {
  address:{city:address.city,street:address.street,house:address.house,lat:address.lat,lon:address.lon,
    isExact:address.isExact,isDemoLavka:address.isDemoLavka,buildingId:address.buildingId},
  location,depotType,
  service:{depotId:info.depotId,depotAddress:info.depotAddress,status:info.status,isOpen:info.isOpen,
    isClosed:info.isClosed,isDisabled:info.isDisabled,currency:info.currency,deliveryTimeText:info.deliveryTimeText,
    defaultDeliveryMethod:info.defaultDeliveryMethod,
    pricingConditions:{deliveryCost:pricing.deliveryCost,minimalCartPrice:pricing.minimalCartPrice},
    // The visible robot offer is resolved from cart promotions or delivery
    // brackets. Its base pricingConditions can disagree with that offer.
    // A base service fee is not a verified quote for the user's basket.
    robotFee:null,
    robotAvailable:typeof info.deliveryMethods?.rover==='boolean' &&
      ['available','unavailable','mandatory'].includes(info.roverAvailability)
      ? info.deliveryMethods.rover && ['available','mandatory'].includes(info.roverAvailability) : null,
    freeDeliveryFrom:free?.thresholdValue},
  serviceQueryMatches:!!match
 };
}"""

FETCH_JSON = r"""async ({url,body}) => {
 let props=window.__PAGE_PROPS__;
 if(!props){try {props=JSON.parse(document.getElementById('__page_props__-data')?.textContent || '{}')}catch {props={}}}
 let state={};try {state=JSON.parse(document.getElementById('storedehydratedstate-data')?.textContent || '{}')}catch {}
 const headers={'Accept':'application/json','Content-Type':'application/json',
  'X-Requested-With':'XMLHttpRequest','X-Lavka-Web-Locale':'ru-RU','X-Lavka-Web-City':'213',
  'X-Captcha-Service':'lavka','X-Captcha-Language':'ru','Accept-Language':'ru'};
 if(props.authProxyCsrfToken) headers['X-Csrf-Token']=props.authProxyCsrfToken;
 if(props.csrfToken) headers['X-Csrf-Token-Bff']=props.csrfToken;
 if(typeof state.data?.jwsToken==='string' && state.data.jwsToken) headers['X-Yandex-Jws']=state.data.jwsToken;
 // Mirror startup.current -> featureFlags.trustedUser -> header helper H.
 // This is a server-supplied boolean, never inferred from a successful login.
 const depotType=state.storage?.depotType ?? 'regular';
 let startup=state.startup || {};
 if(Array.isArray(startup.depots) && startup.depots.length){
   const kind=depot=>depot.isSupermarket?'supermarket':depot.depotCustomTags?.includes('lavka_offline')?'cafe':'regular';
   startup={...startup,...startup.depots.find(depot=>kind(depot)===depotType)};
 }
 const trusted=startup.featureFlags?.trustedUser;
 if(typeof trusted==='boolean') headers['X-Grocery-Trusted-User']=String(trusted);
 const options={method:'POST',credentials:'include',cache:'no-store',headers,body:JSON.stringify(body)};
 const read=async response=>{let data=null;try {data=await response.json()}catch {};return {
   status:response.status,data,captcha:response.headers?.get('x-yandex-captcha')==='captcha'}};
 let result=await read(await fetch(url,options));
 if(result.status===401 && result.data?.code==='INVALID_CSRF_TOKEN' && !result.captcha){
   // Mirror the website's gp/gf retry. Only the explicitly rejected proxy CSRF
   // token is refreshed, once; a CAPTCHA is always left to the person.
   const refresh=async()=>{
     if(props.authProxyCsrfToken && props.authProxyCsrfToken!==headers['X-Csrf-Token']) return true;
     const response=await fetch('/api/v2/csrf_token',{method:'GET',headers,credentials:'include',cache:'no-store'});
     if(!response.ok || response.headers?.get('x-yandex-captcha')==='captcha') return false;
     let data=null;try {data=await response.json()}catch {}
     if(typeof data?.sk!=='string' || !data.sk) return false;
     props.authProxyCsrfToken=data.sk;
     if(window.__PAGE_PROPS__) window.__PAGE_PROPS__.authProxyCsrfToken=data.sk;
     // The site's AuthProxyCt cookie is host-only, Secure, Path=/, one year.
     document.cookie='lavka__auth-proxy-ct='+encodeURIComponent(data.sk)+'; Path=/; Secure; Expires='+new Date(Date.now()+31536000000).toUTCString();
     return true;
   };
   const key='__groceryLavkaCsrfRefresh';
   if(!window[key]) window[key]=refresh().catch(()=>false);
   const pending=window[key];
   let refreshed=false;try {refreshed=await pending}finally {if(window[key]===pending) delete window[key]}
   if(refreshed){headers['X-Csrf-Token']=props.authProxyCsrfToken;result=await read(await fetch(url,options))}
 }
 return result;
}"""


def verify_context(context: dict, req: SearchRequest, *, require_open: bool = True) -> tuple[str | None, str | None]:
    """Return a safe building address or a fixed explanation, never page data."""
    address = context.get("address") or {}
    if address.get("isDemoLavka") is True or address.get("isExact") is not True or not address.get("house"):
        return None, "В Лавке нужен выбранный точный адрес дома; демонстрационный каталог исключён."
    selected = ", ".join(clean(address.get(k)) for k in ("city", "street", "house") if clean(address.get(k)))
    if normalized_address(selected) != normalized_address(req.location.address):
        return None, "Лавка вернула другой адрес вместо запрошенного дома."
    lat, lon = number(address.get("lat")), number(address.get("lon"))
    location = context.get("location")
    if lat is None or lon is None or not isinstance(location, list) or len(location) != 2:
        return None, "Лавка не подтвердила координаты выбранного адреса."
    selected_lon, selected_lat = number(location[0]), number(location[1])
    if selected_lat is None or selected_lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, "Лавка не подтвердила координаты выбранного адреса."
    if not (-90 <= selected_lat <= 90 and -180 <= selected_lon <= 180):
        return None, "Лавка не подтвердила координаты выбранного адреса."
    if distance(req.location.latitude, req.location.longitude, lat, lon) > 150 or distance(lat, lon, selected_lat, selected_lon) > 10:
        return None, "Адрес и координаты каталога Лавки не совпадают с домашней точкой; нужна проверка в магазине."
    if context.get("depotType") != "regular":
        return None, "В Лавке выбран другой режим магазина; переключитесь на обычную Лавку и повторите поиск."
    service = context.get("service") or {}
    if service.get("currency") != "RUB" or not service.get("depotId") or not service.get("depotAddress"):
        return None, "Лавка не подтвердила склад и валюту адресного каталога."
    if require_open and (service.get("isOpen") is not True or service.get("isClosed") is True or service.get("isDisabled") is True or service.get("status") in ("closed", "disabled")):
        return None, "Лавка по выбранному адресу сейчас закрыта или недоступна; наличие для доставки не подтверждено."
    return selected, None


def regular_product_ids(layout: list) -> set[str]:
    result = set()
    for item in layout:
        if not isinstance(item, dict):
            continue
        if item.get("isSupermarket") is True or (item.get("depotType") is not None and item.get("depotType") != "regular"):
            continue
        if item.get("type") == "good" and item.get("depotType") == "regular" and item.get("isSupermarket") is not True and not item.get("retailSlug"):
            if item.get("id"):
                result.add(str(item["id"]))
        # A retail/supermarket container must not turn its children into Lavka.
        if item.get("type") not in ("supermarket_products_suggest", "supermarket_search_products_carousel") and not item.get("retailSlug"):
            children = item.get("items")
            if isinstance(children, list):
                result.update(regular_product_ids(children))
    return result


def product_nutrition(product: dict, amount_unit: str = "g") -> Nutrition:
    traits = ((product.get("options") or {}).get("ingredients") or {}).get("pfcTraits") or []
    if not isinstance(traits, list):
        return Nutrition()
    # The denominator is explicit in the response; ml and g never substitute.
    choices = [("per100ml", "100ml"), ("per100g", "100g")] if amount_unit == "ml" else [("per100g", "100g"), ("per100ml", "100ml")]
    for measure, basis in choices:
        values = {}
        for trait in traits:
            if not isinstance(trait, dict):
                continue
            key = {"calories": "kcal", "protein": "protein", "fat": "fat", "carbohydrate": "carbs", "fiber": "fiber"}.get(trait.get("id"))
            value = number((trait.get("measures") or {}).get(measure))
            if key and value is not None and value >= 0:
                # A kJ label must never be mistaken for kcal.
                unit = clean(trait.get("unit") or trait.get("units")).lower()
                if key == "kcal" and ("кдж" in unit or "kj" in unit):
                    continue
                values[key] = value
        if values:
            evidence = "; ".join(f"{key}: {value}" for key, value in values.items()) + " / " + basis
            return Nutrition(basis=basis, evidence=evidence, **values)
    return Nutrition()


def catalog_body(context):
    address = context["address"]
    body = {"depotType": "regular", "currencySign": "₽", "position": {"location": context["location"]},
            "additionalData": {k: address[k] for k in ("city", "street", "house") if address.get(k)}}
    if address.get("buildingId"):
        body["geoId"] = address["buildingId"]
    return body


def catalog_offers(raw, req, store, selected, stamp):
    products, layout = raw.get("cacheProducts"), raw.get("layoutItems")
    if not isinstance(products, list) or not isinstance(layout, list):
        raise ValueError("Missing search results")
    allowed = regular_product_ids(layout)
    offers = {}
    for product in products:
        if not isinstance(product, dict) or not product.get("id") or product.get("retailSlug"):
            continue
        uid = str(product["id"])
        price = number(product.get("currentPrice"))
        name = clean(product.get("longTitle") or product.get("title"))
        if uid not in allowed or uid in offers or not name or price is None or price <= 0:
            continue
        size, unit = amount_from_name(clean(product.get("amount")))
        slug = product.get("deepLink")
        url = BASE + "/good/" + quote(slug.strip("/"), safe="-_") if isinstance(slug, str) and ":" not in slug else None
        offer = finalize_offer(Offer(id=uid, source="lavka", name=name, price_rub=price, regular_price_rub=number(product.get("oldPrice")),
            store=store, store_context_verified=True, fulfillment="delivery_candidate",
            catalog_context_verified=True, catalog_verified_address=selected, amount=size, amount_unit=unit, url=url,
            availability="unavailable" if product.get("available") is False else "unknown",
            observed_at=stamp, evidence_urls=[BASE + "/", SEARCH_URL]))
        offer.nutrition = product_nutrition(product, offer.amount_unit)
        if relevance(offer, req):
            offers[uid] = offer
    return list(offers.values())


class Lavka:
    id, name = "lavka", "Яндекс Лавка"

    def __init__(self, transport):
        self.t = transport

    async def _fetch(self, page, url, body):
        try:
            response = await page.evaluate(FETCH_JSON, {"url": url, "body": body})
        except Exception as exc:
            raise NeedsLogin("Лавка требует проверки в отдельном окне магазина; повторите поиск после неё.") from exc
        if response.get("captcha") or (response.get("status") == 403 and isinstance(response.get("data"), dict) and response["data"].get("type") == "captcha"):
            raise NeedsLogin("Лавка запросила проверку сайта в видимом окне браузера; повторный вход не требуется.")
        if response.get("status") == 401:
            if (response.get("data") or {}).get("code") == "INVALID_CSRF_TOKEN":
                raise RuntimeError("Лавка не обновила защитный токен запроса; повторный вход не запрашивается.")
            raise NeedsLogin("Лавка не подтвердила авторизацию запроса в отдельном окне магазина.")
        if response.get("status") in (403, 429):
            raise RuntimeError("Лавка отклонила прямой запрос каталога; повторный вход не запрашивается.")
        if response.get("status", 500) >= 400:
            raise RuntimeError("Лавка не вернула каталог; повторите поиск позже.")
        if not isinstance(response.get("data"), dict):
            raise RuntimeError("Формат ответа каталога Лавки изменился; вход повторять не требуется.")
        return response["data"]

    async def search(self, req: SearchRequest) -> SourceResult:
        if self.id not in self.t.pages and not (self.t.runtime / "profiles" / self.id).exists():
            raise NeedsLogin("Войдите в Лавку в отдельном окне и выберите домашний адрес.")
        lock = self.t.locks.setdefault(self.id, asyncio.Lock())
        async with lock:
            page = await self.t.page(self.id)
            try:
                await page.reload(wait_until="domcontentloaded", timeout=30000)
                await page.locator("#storedehydratedstate-data").wait_for(state="attached", timeout=10000)
            except Exception as exc:
                raise NeedsLogin("Лавка требует проверки в отдельном окне магазина; адресный каталог не загрузился.") from exc
            try:
                await page.wait_for_function(WAIT_NATIVE_INIT, timeout=10000)
                context = await page.evaluate(READ_CONTEXT)
            except Exception as exc:
                raise RuntimeError("Сайт Лавки ещё не завершил инициализацию; повторите поиск. Повторный вход не запрашивается.") from exc
            selected, error = verify_context(context, req)
            if error:
                return SourceResult(source=self.id, status="partial", message=error, truncated=True)
            service = context["service"]
            body = catalog_body(context)
            raw = await self._fetch(page, SEARCH_URL, {**body, "text": req.query, "productsLimit": req.per_source_limit,
                                                      "subcategoriesLimit": 0, "useRetail": False, "source": "manual_input"})
            observed = now()
            store = Store(id=str(service["depotId"]), name=self.name, address=clean(service["depotAddress"]))
            pricing = service.get("pricingConditions") or {}
            fee = number(pricing.get("deliveryCost")) if service.get("defaultDeliveryMethod") == "onDemand" else None
            minimum = number(pricing.get("minimalCartPrice"))
            robot = number(service.get("robotFee"))
            robot_available = service.get("robotAvailable") if isinstance(service.get("robotAvailable"), bool) else None
            free_from = number(service.get("freeDeliveryFrom"))
            delivery_quote = DeliveryQuote(eta_text=clean(service.get("deliveryTimeText")) or None, quoted_at=observed,
                                           courier_fee_rub=fee if fee is not None and fee >= 0 else None,
                                           robot_fee_rub=robot if robot is not None and robot >= 0 else None,
                                           robot_available=robot_available,
                                           free_delivery_from_rub=free_from if free_from is not None and free_from >= 0 else None,
                                           quote_context="service_conditions")
            offers = catalog_offers(raw, req, store, selected, observed)
            availability = {str(p.get("id")): p.get("available") for p in raw["cacheProducts"] if isinstance(p, dict)}
            for offer in offers:
                offer.fulfillment = "delivery"
                offer.delivery_address_verified = True
                offer.delivery_verified_address = selected
                offer.availability = "confirmed" if availability.get(offer.id) is True else offer.availability
                offer.minimum_order_rub = minimum if minimum is not None and minimum >= 0 else None
                offer.delivery_quote = delivery_quote
                offer.warnings.append("Полнота каталога и точный остаток неизвестны. Тариф доставки зависит от корзины.")
                if robot_available:
                    offer.warnings.append("Доставка роботом доступна. Цена зависит от условий акции.")
            semaphore = asyncio.Semaphore(3)
            async def enrich(offer):
                try:
                    async with semaphore:
                        result = await self._fetch(page, DETAIL_URL, {**body, "productId": offer.id, "needCatalogPaths": True,
                            "isEcomboReward": False, "rewardPriceTemplate": "", "enableUnavailable": True})
                    product = result.get("product") or {}
                    if str(product.get("id", "")) != offer.id:
                        offer.warnings.append("Карточка не подтвердила идентификатор товара; её КБЖУ не используются.")
                        return
                    nutrition = product_nutrition(product, offer.amount_unit)
                    if nutrition.basis != "unknown":
                        offer.nutrition = nutrition
                    else:
                        offer.warnings.append("КБЖУ на 100 г/мл в карточке не указаны.")
                    detail_price = number(product.get("currentPrice"))
                    if detail_price is not None and detail_price > 0:
                        offer.price_rub = detail_price
                        offer.regular_price_rub = number(product.get("oldPrice"))
                        finalize_offer(offer)
                    detail_available = product.get("available")
                    if detail_available is not None:
                        offer.availability = "confirmed" if detail_available is True else "unavailable" if detail_available is False else "unknown"
                    offer.observed_at = now()
                    offer.evidence_urls.append(DETAIL_URL)
                except Exception:
                    offer.warnings.append("Карточка КБЖУ не ответила; отсутствующие показатели неизвестны.")
            await asyncio.gather(*(enrich(o) for o in offers))
            return SourceResult(source=self.id, status="partial", offers=offers[:req.per_source_limit], stores=[store],
                                observed_at=observed, truncated=True,
                                message="Свежий каталог Лавки для подтверждённого домашнего адреса. Полнота поиска и итоговая стоимость доставки зависят от условий сервиса и корзины.")
