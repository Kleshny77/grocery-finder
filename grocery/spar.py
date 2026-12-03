"""SPAR's current first-party search service and fresh product label pages.

The search location index is not a physical stock count. It cannot confirm a
delivery recipient or shelf stock without a selected retailer fulfillment flow.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from .models import Nutrition, Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import relevance
from .spar_session import READ_PRODUCT_STATE, READ_SELECTED_RECIPIENT, selected_context

SITE = "https://myspar.ru"
DIRECTORY = "https://s.myspar.ru/upload/shops_json.txt"
SEARCH = "https://searchservice-myspar.vk-prod.1221sys.ru/"
CONTEXT_JS = """() => {
 const location=document.querySelector('.js-location[data-shop-code]');
 return {shop_code:location?.dataset.shopCode || null,
 city:location?.textContent?.trim() || null};
}"""
DETAIL_JS = """async (url) => {
 const r=await fetch(url,{credentials:'include',cache:'no-store',signal:AbortSignal.timeout(12000)});
 const observed_at=new Date().toISOString();
 if(!r.ok)return {status:r.status,observed_at};
 const d=new DOMParser().parseFromString(await r.text(),'text/html');
 const root=d.querySelector('.js-element-detail');
 if(!root)return {status:r.status,observed_at};
 const block=d.querySelector('.energy-block');
 const button=root.querySelector('.js-add-to-basket');
 const rows=[...(block?.querySelectorAll('.energy-item')||[])].map(x=>({
  label:x.querySelector('.energy-item__title')?.textContent,
  value:x.querySelector('.energy-item__val')?.textContent}));
 return {status:r.status,observed_at,article:root.dataset.article,
 shop_code:d.querySelector('.js-location[data-shop-code]')?.dataset.shopCode || null,
 price:root.querySelector('.js-item-price')?.textContent,
 unit:root.querySelector('.js-unit.active')?.dataset.unit,
 login_required:!!d.querySelector('.js-open-auth'),button_present:!!button,
 button_enabled:button?button.disabled===false:null,
 other_shop_price:button?!!button.dataset.otherShopPrice:null,
 read_kind:'fetched_page',
 loyalty:/цена по карте/i.test(root.querySelector('.catalog-element__hints')?.textContent||''),
 nutrition_title:block?.querySelector('.energy-block__title')?.textContent,rows};
}"""


def parse_store(raw, req):
    props = raw.get("PROPS") or {}
    try:
        lat,lon = map(float,props.get("COORDS","").split(","))
    except (ValueError,TypeError):
        return None
    if raw.get("ACTIVE") != "Y" or not raw.get("XML_ID") or not props.get("ADDRESS"):
        return None
    return Store(id=str(raw["XML_ID"]),name="SPAR",address=clean(props["ADDRESS"]),latitude=lat,
        longitude=lon,distance_m=distance(req.location.latitude,req.location.longitude,lat,lon))


def parse_nutrition(detail):
    title=clean(detail.get("nutrition_title")).lower()
    basis="100ml" if re.search(r"100\s*(?:мл|ml)",title) else "100g" if re.search(r"100\s*(?:г|g)\b",title) else "unknown"
    values,evidence={},[]
    for row in detail.get("rows") or []:
        label,value=clean(row.get("label")).lower(),number(row.get("value"))
        if value is None or value < 0:
            continue
        key=next((k for k,p in (("kcal",r"ккал"),("protein",r"^белк"),("fat",r"^жир"),
                      ("carbs",r"^углевод"),("fiber",r"клетчат|пищев.*волокн")) if re.search(p,label)),None)
        if key:
            values[key]=value
            evidence.append(f"{label}: {value}")
    return Nutrition(basis=basis,evidence=clean(detail.get("nutrition_title"))+"; "+"; ".join(evidence) if evidence else None,**values)


def parse_product(raw, detail, store, req, observed, recipient=None):
    if not raw.get("id"):
        return None
    location_ids=(raw.get("location") or {}).get("id") or []
    if store and store.id not in {str(x) for x in location_ids}:
        return None
    native_price=number(detail.get("price"))
    current=bool(store and detail.get("article")==str(raw.get("vendorCode")) and detail.get("shop_code")==store.id
                 and native_price is not None and native_price>0 and clean(detail.get("unit")))
    price=number(detail.get("price")) if current else number(raw.get("price"))
    if not price or price<=0:
        return None
    unit_data=raw.get("unit") or {}
    kind=clean(detail.get("unit") if current else unit_data.get("name")).lower()
    minimum=number(unit_data.get("min"))
    if kind in ("шт","шт.") and minimum and minimum != 1:
        return None
    if kind not in ("шт","шт.","кг","100г","100 г","л"):
        return None
    regular=number(raw.get("price_old"))
    if kind in ("100г","100 г"):
        price*=10
        if regular:
            regular*=10
    basis="kg" if kind in ("кг","100г","100 г") else "liter" if kind=="л" else "package"
    name=clean(raw.get("name"));amount,unit=amount_from_name(name)
    warnings=["Нативный поисковый каталог SPAR; остаток магазина и доставка на домашний адрес не подтверждены."]
    if not current:
        warnings.append("Цена получена из поискового индекса; карточка в выбранном контексте не подтвердила её.")
    if kind in ("100г","100 г"):
        warnings.append("Цена за 100 г пересчитана в цену за кг; итоговая сумма зависит от веса.")
    label_detail=detail if detail.get("article")==str(raw.get("vendorCode")) else {}
    if not label_detail.get("nutrition_title"):
        warnings.append("КБЖУ из текущей карточки получить не удалось.")
    recipient_matches=bool(recipient and store and recipient.get("shop_code")==store.id)
    if recipient_matches:
        warnings[0]="Дом доставки выбран в профиле SPAR; текущий остаток товара по этому адресу ещё не подтверждён."
    offer=finalize_offer(Offer(id=str(raw["id"]),source="spar",name=name,url=raw.get("url"),
        price_rub=price,regular_price_rub=regular,
        requires_loyalty=bool(detail.get("loyalty")),amount=amount,amount_unit=unit,price_basis=basis,
        nutrition=parse_nutrition(label_detail),store=store,store_context_verified=current,
        fulfillment="delivery_candidate",availability="unknown",warnings=warnings,
        delivery_address_verified=recipient_matches,
        delivery_verified_address=recipient["address"] if recipient_matches else None,
        evidence_urls=[SEARCH,raw.get("url") or SITE,DIRECTORY],
        observed_at=(detail.get("observed_at") or observed) if current else observed))
    return offer if relevance(offer,req) else None


class Spar:
    id,name="spar","SPAR"

    def __init__(self,transport):
        self.t=transport

    async def recipient(self,page,req):
        if page is None:
            return None
        try:
            return selected_context(await page.evaluate(READ_SELECTED_RECIPIENT),req)
        except Exception:
            return None

    @staticmethod
    def same_recipient(first,second):
        keys=("address","latitude","longitude","shop_code")
        return bool(first and second and all(first.get(k)==second.get(k) for k in keys))

    async def search(self,req):
        r=await self.t.http.get(DIRECTORY)
        r.raise_for_status(); raw=r.json()
        if not isinstance(raw.get("ITEMS"),list):
            raise RuntimeError("Формат списка магазинов SPAR изменился.")
        stores=[s for row in raw["ITEMS"] if (s:=parse_store(row,req))]
        stores.sort(key=lambda s:s.distance_m)
        if not stores:
            return SourceResult(source=self.id,status="partial",message="Не удалось прочитать магазины SPAR.")
        page,context=getattr(self.t,"pages",{}).get(self.id),{}
        runtime=getattr(self.t,"runtime",None)
        login_requested=bool(runtime and (Path(runtime)/"login-requested-spar").exists())
        # A public catalog lookup must not open a large Chrome profile. This
        # private marker records an explicit window request, never auth/home proof.
        if page is not None or (login_requested and getattr(self.t,"browser_enabled",False)):
            try:
                if page is None:
                    page=await self.t.page(self.id)
                try:
                    await page.wait_for_selector('.js-location[data-shop-code]',state='attached',timeout=7000)
                except Exception:
                    pass
                context=await page.evaluate(CONTEXT_JS)
            except Exception:
                page=None
        recipient=await self.recipient(page,req)
        scope_code=recipient["shop_code"] if recipient else context.get("shop_code")
        chosen=next((s for s in stores if s.id==scope_code),None)
        if chosen is None and recipient:
            # A native delivery warehouse can be absent from the physical map.
            # Do not substitute the nearest shop for its actual catalog scope.
            chosen=Store(id=recipient["shop_code"],name="SPAR")
        if chosen is None:
            chosen=stores[0]
        r=await self.t.http.get(SEARCH,params={"query":req.query,"location":chosen.id,
            "isWeb":"true","limit":req.per_source_limit})
        r.raise_for_status();data=r.json();observed=now()
        rows=data.get("products")
        if not isinstance(rows,list):
            raise RuntimeError("Формат нативного поиска SPAR изменился.")
        sem=asyncio.Semaphore(3)
        async def read(row):
            detail={}
            if page and str(row.get("url","")).startswith(SITE+"/"):
                async with sem:
                    try:
                        # Reading an already open product uses its hydrated
                        # native state. Never navigate away from a user's form.
                        current_url=str(getattr(page,"url","")).split("?",1)[0].rstrip("/")
                        target=str(row["url"]).split("?",1)[0].rstrip("/")
                        detail=await page.evaluate(READ_PRODUCT_STATE) if current_url==target else await page.evaluate(DETAIL_JS,row["url"])
                    except Exception:pass
            # Neither an active cart button nor search-location membership
            # establishes a stock contract. Availability remains unknown until
            # positive native stock evidence is observed and implemented.
            return parse_product(row,detail,chosen,req,observed,recipient=recipient)
        found=await asyncio.gather(*(read(p) for p in rows[:req.per_source_limit]))
        after=await self.recipient(page,req) if recipient else None
        changed=bool(recipient and not self.same_recipient(recipient,after))
        if changed:
            recipient=None
            for offer in found:
                if offer:
                    offer.delivery_address_verified=False
                    offer.delivery_verified_address=None
                    offer.store_context_verified=False
                    offer.warnings.insert(0,"Во время поиска изменился выбранный получатель SPAR; адрес и контекст товара требуют повторной проверки.")
        note=("Выбранный дом и магазин доставки SPAR прочитаны из личного профиля до и после поиска. Наличие товара пока не подтверждено; кнопка заказа не считается доказательством остатка."
              if recipient else "Получены свежие цены нативного поиска SPAR и доступные этикетки; остаток и доставка на домашний адрес не подтверждены. Нужен выбранный адрес в профиле SPAR.")
        if changed:
            note="Во время поиска изменился адресный контекст SPAR; подтверждение дома снято. "+note
        if stores[0].distance_m>req.location.radius_m:
            note+=" По официальному списку физических SPAR в заданном радиусе нет."
        offers=[o for o in found if o]
        displayed=list({s.id:s for s in [chosen,*stores[:3]]}.values())
        total=number(data.get("total"))
        total=int(total) if total is not None and total >= 0 and total.is_integer() else None
        return SourceResult(source=self.id,status="partial",offers=offers,stores=displayed,message=note,
            read_method="native_browser" if recipient else "api",truncated=total is None or total>len(rows),
            browser_evidence={"locator_count":len(stores),
                "nearby_count":sum(s.distance_m<=req.location.radius_m for s in stores),
                "search_scope":"selected_recipient" if recipient else "shop_reference",
                "branches":[dict(store_id=s.id,address=s.address,
                    state=("offers" if offers else "no_matches") if s.id==chosen.id else "not_checked",
                    returned_rows=len(rows) if s.id==chosen.id else None,
                    reported_total=total if s.id==chosen.id else None) for s in displayed]})
