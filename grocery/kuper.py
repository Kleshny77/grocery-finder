"""Read-only Kuper access guard; no catalog success without live catalog proof.

The user already tried the site's manual challenge unsuccessfully. This guard
does not open another login window, repeat a CAPTCHA, solve it or emulate tokens.
"""
from __future__ import annotations

import httpx

from .access import access_failure
from .models import SourceResult, Store
from .normalize import clean, distance, number

SITE = "https://kuper.ru"
STORES = SITE + "/api/v2/stores"
PRODUCTS = SITE + "/api/v2/products"
READ_STATE = r"""() => {
 const text=document.body?.innerText || '';
 return {
  blocked:/forbidden|access denied|доступ\s+(?:временно\s+)?(?:запрещ[её]н|ограничен)/i.test(text),
  challenge:/разверните\s+картинку|подтвердите.{0,30}(?:человек|робот)|captcha|hcheck/i.test(text)
    || /\/xpvnsulc\//.test(location.pathname)
 };
}"""


class KuperAccess:
    id, name = "kuper", "Купер"

    def __init__(self, transport):
        self.t = transport

    def blocked(self):
        return SourceResult(source=self.id, status="network_blocked", read_method="access_check",
            truncated=True, message="Купер блокирует чтение каталога. Пользователь уже пробовал проверку сайта, она не прошла; повторный вход и повтор CAPTCHA не запрашиваются. Цены, доступные сети и доставка на домашний адрес не получены.")

    async def search(self, req):
        # Inspect only an already open page; never launch or foreground one.
        page = getattr(self.t, "pages", {}).get(self.id)
        if page:
            try:
                state = await page.evaluate(READ_STATE)
                if state.get("blocked") or state.get("challenge"):
                    return self.blocked()
            except Exception:
                pass
        # The public read-only route may become available after the retailer
        # resolves the block. A successful locator still is not a product API.
        try:
            native = getattr(self.t, "kuper_stores", None)
            if native:
                response = await native(req.location.latitude, req.location.longitude)
            else:
                response = await self.t.http.get(STORES, params={"lat":req.location.latitude,
                    "lon":req.location.longitude,"shipping_method":"delivery"})
            failure = access_failure(self.id, self.name, response)
            if failure:
                return failure
            data = response.json()
        except (httpx.HTTPError, ValueError) as error:
            return SourceResult(source=self.id, status="error", read_method="access_check", truncated=True,
                message=f"Не удалось проверить доступ к Куперу ({type(error).__name__}). Каталог и доставка по адресу не получены; повторный вход не запрашивается.")
        # No guessed product parser or canned result is promoted to a connector.
        if not isinstance(data,(dict,list)):
            return SourceResult(source=self.id, status="error", read_method="access_check",
                message="Купер вернул ответ без списка магазинов.")
        rows = data.get("stores") if isinstance(data, dict) else data
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return SourceResult(source=self.id, status="error", read_method="access_check",
                error_code="invalid_locator", message="Купер вернул ответ без проверяемого списка магазинов.")
        stores = []
        seen = set()
        for row in rows:
            location = row.get("location") or {}
            lat, lon = number(location.get("lat")), number(location.get("lon"))
            if row.get("vertical") != "grocery" or not row.get("id") or lat is None or lon is None:
                continue
            metres = distance(req.location.latitude, req.location.longitude, lat, lon)
            if metres <= req.location.radius_m and str(row["id"]) not in seen:
                seen.add(str(row["id"]))
                stores.append(Store(id=str(row["id"]), name=clean(row.get("name")),
                    address=clean(location.get("full_address")), latitude=lat, longitude=lon, distance_m=metres))
        stores.sort(key=lambda s: s.distance_m)
        return SourceResult(source=self.id, status="partial", read_method="access_check", truncated=True,
            error_code="catalog_context_unverified", stores=stores,
            browser_evidence={"locator":{"scope":"delivery_locator", "returned_rows":len(rows), "grocery_nearby":len(stores)},
                "catalog_state":"unverified", "branches":[{"store_id":s.id, "address":s.address,
                    "state":"not_checked", "reason":"catalog_context_unverified"} for s in stores]},
            message=f"Купер вернул справочник с {len(stores)} продуктовыми точками в радиусе. "
                    "Подключены только данные справочника. Каталог товаров, цены и выбранный дом не подтверждены.")


Kuper = KuperAccess
