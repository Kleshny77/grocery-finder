"""Read Lavka's public storefront in an isolated, address-selected HTTP session."""
import asyncio
import json
import re
from urllib.parse import quote

import httpx

from .access import access_failure
from .lavka import BASE, DETAIL_URL, SEARCH_URL, catalog_body, catalog_offers, product_nutrition, verify_context
from .models import SourceResult, Store, now
from .normalize import clean


def page_json(page, element_id):
    tag = re.search(r'<script\b[^>]*\bid="' + re.escape(element_id) + r'"[^>]*>(.*?)</script>', page, re.S)
    if not tag:
        raise ValueError("Missing storefront data")
    return json.loads(tag[1])


def storefront_context(page):
    state = page_json(page, "storedehydratedstate-data")
    queries = page_json(page, "__react_query_state__-data")["queries"]
    location = (state.get("depotLocation") or {}).get("locationArr")
    mode = (state.get("storage") or {}).get("depotType") or "regular"
    key = ["CommonServiceInfo", mode, *(location or [])]
    service = next((q["state"]["data"] for q in queries if q.get("queryKey", [])[:4] == key), {})
    declared = (state.get("serviceInfo") or {}).get(mode) or {}
    if not service or str(service.get("depotId", "")) != str(declared.get("depotId", "")):
        raise ValueError("Location and storefront warehouse do not match")
    return {"address": state.get("currentAddress") or {}, "location": location, "depotType": mode, "service": service}


class LavkaHttp:
    id, name = "lavka", "Яндекс Лавка"
    background_http = True

    def __init__(self, transport):
        pass

    async def search(self, req):
        geo = {"latitude": req.location.latitude, "longitude": req.location.longitude}
        async with httpx.AsyncClient(base_url=BASE, timeout=10) as client:
            client.cookies.set("lavka__lastaddress", quote(json.dumps(geo, separators=(",", ":")), safe=""),
                               domain="lavka.yandex.ru", path="/")
            return await self.read(client, req)

    async def read(self, client, req):
        page = await client.get("/")
        failure = access_failure(self.id, self.name, page)
        if failure:
            return failure
        context = storefront_context(page.text)
        selected, error = verify_context(context, req, require_open=False)
        if error:
            return SourceResult(source=self.id, status="unsupported_region", message=error)
        props = page_json(page.text, "__page_props__-data")
        headers = {"Origin": BASE, "Referer": BASE + "/", "X-Requested-With": "XMLHttpRequest",
                   "X-Lavka-Web-Locale": "ru-RU", "X-Csrf-Token": props["authProxyCsrfToken"],
                   "X-Csrf-Token-Bff": props["csrfToken"]}
        body = catalog_body(context)
        response = await client.post(SEARCH_URL, headers=headers, json={**body, "text": req.query,
            "productsLimit": req.per_source_limit, "subcategoriesLimit": 0, "useRetail": False, "source": "manual_input"})
        failure = access_failure(self.id, self.name, response)
        if failure:
            return failure
        stamp = now()
        service = context["service"]
        store = Store(id=str(service["depotId"]), name=self.name, address=clean(service["depotAddress"]))
        offers = catalog_offers(response.json(), req, store, selected, stamp)
        selected_offers = offers[:req.per_source_limit]

        async def label(offer):
            try:
                response = await client.post(DETAIL_URL, headers=headers, json={**body, "productId": offer.id,
                    "needCatalogPaths": True, "isEcomboReward": False, "rewardPriceTemplate": "", "enableUnavailable": True})
                response.raise_for_status()
                product = response.json().get("product") or {}
                if str(product.get("id", "")) == offer.id and not product.get("retailSlug"):
                    nutrition = product_nutrition(product, offer.amount_unit)
                    if nutrition.basis != "unknown":
                        offer.nutrition = nutrition
                        offer.evidence_urls.append(DETAIL_URL)
            except (httpx.HTTPError, AttributeError, ValueError, TypeError):
                return

        # Keep search lightweight: at most six additional labels, two at once.
        targets = [o for o in selected_offers if o.nutrition.basis == "unknown"][:6]
        for index in range(0, len(targets), 2):
            await asyncio.gather(*(label(o) for o in targets[index:index + 2]))
        return SourceResult(source=self.id, status="partial", stores=[store], offers=selected_offers, observed_at=stamp,
            truncated=True, message=f"Каталог Лавки для дома {selected}. Склад — {store.address}.",
            browser_evidence={"selected_address": selected, "depot_id": store.id, "catalog_channel": "direct"})
