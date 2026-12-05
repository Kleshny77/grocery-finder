"""Conservative native X5 readers; a blocked site never produces sample offers.

Store/catalog routes are the native endpoints documented by the public clients
linked in X5_IMPLEMENTATION below. Their current reachability is checked at run
time. Pyaterochka uses a compatible HTTP client and the native client headers;
it does not open a browser, solve CAPTCHA or create an account.
"""
from __future__ import annotations

import asyncio
import re
import time
from email.utils import parsedate_to_datetime
from math import isfinite
from urllib.parse import urlencode

import httpx

from .background_worker import access_code
from .catalog_labels import attach_x5_label_origin
from .market import variant_name_tokens
from .normalize import radius_bounds
from .models import Nutrition, Offer, QuantityPromotion, SearchRequest, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import relevance
from .product_links import pyaterochka_product_url, live_pyaterochka_url
from .transport import NeedsLogin, NetworkBlocked
from .product_media import attach_photo,x5_image_urls


X5_IMPLEMENTATION = {
    "pyaterochka": {
        "kind": "store_catalog", "live_catalog_verified": False,
        "official_site": "https://5ka.ru/",
        "route_reference": "https://github.com/dreamcatchered/pyaterochka-mcp-tool/blob/main/pyaterochka_store_api.py",
    },
    "chizhik": {
        "kind": "store_catalog", "live_catalog_verified": False,
        "official_site": "https://chizhik.club/catalog/",
        "route_reference": "https://github.com/Open-Inflation/chizhik_api/blob/main/chizhik_api/endpoints/catalog.py",
    },
    "perekrestok": {
        "kind": "access_guard_only", "live_catalog_verified": False,
        "official_site": "https://www.perekrestok.ru/",
        "route_reference": "https://github.com/Open-Inflation/perekrestok_api/blob/main/perekrestok_api/endpoints/geolocation.py",
    },
}


def rows(value, keys=("items", "stores", "shops", "products", "results", "data")):
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in keys:
            child = value.get(key)
            if isinstance(child, list):
                return [item for item in child if isinstance(item, dict)]
            if isinstance(child, dict):
                result = rows(child, keys)
                if result:
                    return result
    return []


def store_search_page(payload, store_id):
    """Distinguish a valid empty listing from a missing or damaged X5 page."""
    verified = True
    while isinstance(payload, dict):
        if payload.get('error') or payload.get('errors') or payload.get('success') is False:
            return None, False
        verified = verified and not conflicting_store(payload,store_id)
        payload = next((payload[key] for key in ('products','items','results','data')
                        if isinstance(payload.get(key),(list,dict))),None)
    if not isinstance(payload,list) or any(not isinstance(row,dict) for row in payload):
        return None, False
    ids = [row.get('plu') or row.get('id') for row in payload]
    if (any(type(sku) not in (int,str) or not re.fullmatch(r'[0-9]+',str(sku)) for sku in ids)
            or len(set(map(str,ids))) != len(ids)):
        return None, False
    return payload, verified and not any(conflicting_store(row,store_id) for row in payload)


def ordinary_price(value):
    if isinstance(value, dict):
        sale = single_item_sale(value)
        if sale:
            return sale[0]
        return number(value.get("regular"))
    if isinstance(value, list):
        sale = single_item_sale(value)
        if sale:
            return sale[0]
        prices = [number(item.get("value")) for item in value if isinstance(item, dict)
                  and item.get("placement_type") == "regular_primary"]
        prices = [price for price in prices if price is not None and price > 0]
        if len(prices) == 1:
            return prices[0]
        # Native detail cards put the single-item price beside a multi-buy offer.
        if quantity_promotion(value):
            ordinary = [number(item.get('value')) for item in value if isinstance(item, dict)
                        and item.get('placement_type') == 'regular_secondary']
            return ordinary[0] if len(ordinary) == 1 else None
    return None


def single_item_sale(value):
    """Native discount, excluding CPD, cart thresholds and signed promotions."""
    if isinstance(value, dict):
        current, reference = number(value.get('discount')), number(value.get('regular'))
    elif isinstance(value, list):
        primary = [r for r in value if isinstance(r, dict) and r.get('placement_type') == 'promotional_primary']
        secondary = [r for r in value if isinstance(r, dict) and r.get('placement_type') == 'regular_secondary']
        if len(primary) != 1 or len(secondary) != 1 or clean(primary[0].get('price_signature')):
            return None
        current, reference = number(primary[0].get('value')), number(secondary[0].get('value'))
    else:
        return None
    return (current, reference) if current is not None and reference is not None and 0 < current < reference else None


def quantity_promotion(value):
    """Only the explicitly labelled native 'от N шт' condition is understood."""
    if not isinstance(value, list):
        return None
    primary = [row for row in value if isinstance(row, dict) and row.get('placement_type') == 'promotional_primary']
    secondary = [row for row in value if isinstance(row, dict) and row.get('placement_type') == 'regular_secondary']
    if len(primary) != 1 or len(secondary) != 1:
        return None
    condition = clean(primary[0].get('price_signature'))
    match = re.fullmatch(r'от\s+(\d+)\s+шт\.?', condition, re.I)
    price, ordinary = number(primary[0].get('value')), number(secondary[0].get('value'))
    if not match or not 2 <= int(match[1]) <= 100 or price is None or ordinary is None or not 0 < price < ordinary:
        return None
    return QuantityPromotion(price_rub=price, minimum_quantity=int(match[1]), condition=condition)


def stock_signal(data):
    """Keep availability and quantity from one explicit store response."""
    raw = data.get("stock")
    if isinstance(raw, str) and not re.fullmatch(r"[0-9]+(?:[.,][0-9]+)?", raw.strip()):
        raw = None
    quantity = number(raw) if type(raw) in {int, float, str} else None
    if quantity is not None and (quantity < 0 or not isfinite(quantity)):
        quantity = None
    available = data.get("is_available")
    if available is False or quantity == 0:
        return quantity, "unavailable"
    if available is True or quantity is not None:
        return quantity, "confirmed"
    return None, "unknown"


def package_title(name, detail):
    detail_name = clean(detail.get('name') or detail.get('title'))
    package = clean(detail.get('package_quantity'))
    named, detailed, declared = map(amount_from_name, (name, detail_name, package))
    if len({size for size in (named, detailed, declared) if size[0] is not None}) > 1:
        return None
    if named[0] is not None:
        return name
    if detailed[0] is not None:
        return detail_name
    return f'{name} {package}' if declared[0] is not None else name


def x5_detail_identity(anchor):
    if not isinstance(anchor,dict):
        return None
    sku, name = anchor.get('sku'), anchor.get('name')
    amount, unit = anchor.get('amount'), anchor.get('amount_unit')
    if (not isinstance(sku,str) or not re.fullmatch(r'[1-9][0-9]{0,15}',sku)
            or not isinstance(name,str) or not 1 <= len(name) <= 500
            or type(amount) not in (int,float) or not 0 < amount <= 1_000_000
            or unit not in {'g','ml','piece'} or amount_from_name(name) != (amount,unit)):
        return None
    return sku,clean(name).casefold(),amount,unit


def x5_detail_anchor(value, store_id, stamp, listing_url):
    raw_id = value.get('plu') or value.get('id')
    if type(raw_id) not in (str,int) or value.get('uom') not in (None,'шт'):
        return None
    name = clean(value.get('name') or value.get('title'))
    title = package_title(name,value)
    if not title:
        return None
    amount, unit = amount_from_name(title)
    anchor = {'sku':str(raw_id),'name':title,'amount':amount,'amount_unit':unit,
              'store_id':store_id,'listed_at':stamp,'listing_url':listing_url}
    return anchor if x5_detail_identity(anchor) else None


def native_nutrition(data):
    basis = data.get('_published_label_basis') or {}
    if not isinstance(basis, dict) or basis.get('basis') != '100g' or not basis.get('evidence_url'):
        from .providers import extract_nutrition
        return extract_nutrition(data)
    values = {}
    rows = data.get('nutrients')
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        label, value = clean(row.get('text')).lower(), number(row.get('value'))
        field = {'белки':'protein','жиры':'fat','углеводы':'carbs','ккал':'kcal',
                 'клетчатка':'fiber','пищевые волокна':'fiber'}.get(label)
        if field and value is not None and value >= 0:
            values[field] = value
    return Nutrition(basis='100g', **values,
        evidence='Текущий ответ выбранного филиала; сайт подписывает блок nutrients «Пищевая ценность на 100 г». ' + basis['evidence_url'])


def conflicting_store(payload, store_id):
    """Reject an explicit conflicting store rather than assuming the URL won."""
    if not isinstance(payload, dict):
        return False
    for key in ("sapCode", "sap_code", "storeSapCode", "store_id", "storeId", "storeCode", "store_code"):
        if payload.get(key) is not None and str(payload[key]) != str(store_id):
            return True
    for key in ("store", "context", "meta"):
        if isinstance(payload.get(key), dict) and conflicting_store(payload[key], store_id):
            return True
    return False


def matches_store(payload, store_id):
    if not isinstance(payload, dict):
        return False
    identity_keys = ("sapCode", "sap_code", "storeSapCode", "store_id", "storeId", "storeCode", "store_code")
    return any(str(payload.get(key, "")) == store_id for key in identity_keys) or any(
        matches_store(payload.get(key), store_id) for key in ("store", "context", "meta")
    )


def x5_access_failure(error, stage):
    reason = "needs_login" if isinstance(error, NeedsLogin) else "access_check"
    failure = {"stage": stage, "code": reason}
    if isinstance(error, (NeedsLogin, NetworkBlocked)):
        return failure
    if not isinstance(error, httpx.HTTPStatusError):
        return None
    response = error.response
    retry = response.headers.get("Retry-After")
    if response.status_code not in (401, 403, 429) and retry is None:
        return None
    failure.update(code=access_code(response.status_code, "rate_limited"), http_status=response.status_code)
    if retry and len(retry) <= 64:
        try:
            stamp = time.time()
            deadline = stamp + int(retry) if retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
            if deadline > stamp:
                failure["retry_after"] = deadline
        except (OverflowError, OSError, TypeError, ValueError):
            pass
    return failure


class X5Read:
    id = ""
    name = ""

    def __init__(self, transport):
        self.t = transport

    async def get(self, url, **params):
        # Reuse an explicitly opened normal browser session when available. A
        # direct 403 must not automatically launch three new login windows.
        if self.id in getattr(self.t, "pages", {}):
            page = self.t.pages[self.id]
            text = await page.locator("body").inner_text(timeout=5000)
            if "Проблемы со связью" in text or "Service_connect@x5" in text:
                raise NetworkBlocked(f"{self.name}: сайт X5 блокирует соединение до входа. Каталог и наличие не получены; пароль/SMS-код не устраняют эту страницу блокировки.")
            if any(marker in text.lower() for marker in ("я не робот", "подтвердите, что вы человек", "captcha")):
                raise NeedsLogin(f"{self.name}: требуется ручная проверка в окне магазина. Автоматически проверка не выполняется.")
            return await self.t.browser_json(self.id, url, params=params)
        return await self.t.json(url, params=params, source=self.id, browser_fallback=False)

    def failure(self, error):
        if isinstance(error, NetworkBlocked) or (isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 403):
            status = "network_blocked"
            message = f"{self.name}: сервис X5 отклонил чтение каталога (HTTP 403) до входа. Розничные цены не получены."
        elif isinstance(error, NeedsLogin) or (isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403)):
            status = "needs_login"
            message = f"{self.name}: нужна действующая сессия фонового подключения. Цены пока недоступны; окна автоматически не открываются."
        else:
            status = "error"
            message = f"{self.name}: не удалось прочитать текущие данные магазина ({type(error).__name__})."
        return SourceResult(source=self.id, status=status, message=message)


class ScopedX5Catalog(X5Read):
    catalog_base = ""

    async def store_payload(self, request):
        raise NotImplementedError

    def catalog_store_id(self, value):
        # A map's generic `id` can identify a map record, not the catalog's SAP
        # store. Do not silently use it as an inventory scope.
        return value.get("sapCode") or value.get("sap_code") or value.get("storeSapCode") or value.get("store_id")

    def parse_stores(self, data, request):
        found = {}
        unmapped = 0
        for value in rows(data):
            store_id = self.catalog_store_id(value)
            position = value.get("location") or value.get("coordinates") or value
            latitude = number(position.get("latitude", position.get("lat"))) if isinstance(position, dict) else None
            longitude = number(position.get("longitude", position.get("lon"))) if isinstance(position, dict) else None
            address = value.get("address") or value.get("full_address") or value.get("storeAddress") or value.get("shop_address")
            if isinstance(address, dict):
                address = address.get("full_address") or address.get("formatted_address") or address.get("formattedAddress") or address.get("full")
            if not store_id:
                unmapped += 1
                continue
            if latitude is None or longitude is None or not clean(address):
                continue
            model = Store(id=str(store_id), name=self.name, address=clean(address), latitude=latitude, longitude=longitude,
                          distance_m=distance(request.location.latitude, request.location.longitude, latitude, longitude))
            found[model.id] = model
        return sorted(found.values(), key=lambda value: value.distance_m), unmapped

    async def search(self, request: SearchRequest):
        try:
            return await self._search(request)
        except Exception as error:
            return self.failure(error)

    async def _search(self, request):
        raw_stores = await self.store_payload(request)
        stores, unmapped = self.parse_stores(raw_stores, request)
        nearby = [store for store in stores if store.distance_m <= request.location.radius_m]
        if request.pyaterochka_store in ("37PB", "33BA"):
            corpus = {"37PB": "3", "33BA": "1"}[request.pyaterochka_store]
            address_pattern = rf"амурская(?:\s+(?:ул|улица))?[.,\s]*(?:д(?:ом)?[.\s]*)?1\s*[аa][.,\s]*(?:к(?:орп(?:ус)?)?|стр(?:оение)?)[.\s]*{corpus}(?![а-яa-z0-9])"
            if not nearby or not re.search(address_pattern, nearby[0].address.lower()):
                return SourceResult(source=self.id, status="error", read_method="access_check",
                    message="Карточка X5 не подтвердила адрес, корпус и координаты выбранной точки.")
        if not nearby:
            message = "Нет подтверждённых магазинов в радиусе; доставка на указанный адрес не проверена."
            if unmapped:
                message += " Идентификаторы карты не сопоставлены с каталогом; остатки по ним не запрашиваются."
            return SourceResult(source=self.id, status="partial", stores=stores[:10], message=message, truncated=bool(unmapped))
        semaphore = asyncio.Semaphore(1 if self.id == "pyaterochka" else 2)
        access_failure = None
        detail_anchors, detail_observations, stock_observations = {}, {}, {}
        price_evidence = []
        offers = []
        failures = []
        unreadable_stores = []
        access_errors = []
        truncated = bool(unmapped)

        def observed_detail(store_id, sku, state, stamp, *, name=None):
            anchor = detail_anchors.get(store_id,{}).get(sku)
            if anchor is None:
                return
            event = {'state':state,'observed_at':stamp,'identity':list(x5_detail_identity(anchor)),
                     'source_url':f'{self.catalog_base}/catalog/v2/stores/{store_id}/products/{sku}'}
            if name is not None:
                event['verified_name'] = name
            detail_observations.setdefault(store_id,{})[sku] = event
            return event

        def observed_stock(anchor, payload, quantity, availability, scope, source_url, stamp):
            if availability == 'unknown':
                return
            sku = anchor['sku']
            proof = {'identity':list(x5_detail_identity(anchor)), 'observed_at':stamp, 'source_url':source_url}
            if quantity is not None:
                proof['catalog_quantity'] = quantity
            if type(available := payload.get('is_available')) is bool:
                proof['reported_available'] = available
            stock_observations.setdefault(anchor['store_id'],{}).setdefault(sku,{})[scope] = proof

        async def product(value, store, search_url, search_verified, search_time, search_identity, read_label=True):
            nonlocal access_failure
            prices = value.get("prices") or {}
            # These scoped X5 endpoints use labelled ruble prices. Unknown price
            # shapes, personal discounts and an unspecified promotion are not
            # treated as an ordinary universally payable price.
            price = ordinary_price(prices)
            product_id = value.get("plu") or value.get("id")
            if price is None or price <= 0 or product_id is None:
                return None
            product_id = str(product_id)
            detail_url = f"{self.catalog_base}/catalog/v2/stores/{store.id}/products/{product_id}"
            consistent = search_verified and not conflicting_store(value, store.id)
            explicit_store = search_identity or matches_store(value, store.id)
            verified = consistent and (self.id != "pyaterochka" or explicit_store)
            stock, availability = stock_signal(value)
            stock_observed = verified and availability != "unknown"
            result = Offer(id=product_id, source=self.id, name=clean(value.get("name") or value.get("title")), price_rub=price,
                           catalog_product_id=product_id if self.id == 'pyaterochka' else None,
                           url=pyaterochka_product_url(product_id) if self.id == 'pyaterochka' else None,
                           live_catalog_url=live_pyaterochka_url(product_id, store.id) if self.id == 'pyaterochka' else None,
                           regular_price_rub=single_item_sale(prices)[1] if single_item_sale(prices) else None,
                           store=store, store_context_verified=verified, fulfillment="pickup", stock=stock, availability=availability,
                           stock_observed_at=search_time if stock_observed else None,
                           stock_evidence="x5_store_search" if stock_observed else None,
                           evidence_urls=[search_url + "?" + urlencode({"q": request.query, "mode": "store"})],
                           observed_at=search_time)
            result = finalize_offer(result)
            attach_photo(result,product_id,result.name,x5_image_urls(value),search_time)
            anchor = detail_anchors.get(store.id,{}).get(product_id)
            if (self.id == 'pyaterochka' and verified and value.get('uom') == 'шт' and anchor
                    and (result.amount,result.amount_unit) == (anchor['amount'],anchor['amount_unit'])):
                result.price_context_method = 'x5_selected_store_search'
            if not relevance(result, request):
                if self.id == 'pyaterochka' and result.price_context_method == 'x5_selected_store_search':
                    # Preserve a payable address price without expanding the query's visible results or PDP reads.
                    price_evidence.append(result.model_copy(deep=True,update={
                        'stock':None,'availability':'unknown','stock_observed_at':None,'stock_evidence':None}))
                return None
            if not read_label:
                result.warnings.append("Подробная карточка этой позиции не прочитана: за поиск проверяется до 12 карточек. КБЖУ и условия дополнительных ценовых акций неизвестны.")
                return result
            try:
                async with semaphore:
                    if access_failure is not None:
                        result.warnings.append("Подробные карточки «Пятёрочки» временно недоступны. Показаны данные адресной выдачи.")
                        return result
                    try:
                        detail = await self.get(detail_url, mode="store", include_restrict="true")
                    except (httpx.HTTPStatusError, NetworkBlocked, NeedsLogin) as error:
                        if self.id == "pyaterochka":
                            access_failure = x5_access_failure(error, "detail")
                            observed_detail(store.id,product_id,'read_failed',now())
                        raise
                detail_observed_at = now()
                envelope_conflicts = conflicting_store(detail, store.id)
                if isinstance(detail, dict) and isinstance(detail.get("data"), dict):
                    detail = detail["data"]
                detail_id = detail.get("plu") or detail.get("id") if isinstance(detail, dict) else None
                if str(detail_id) != product_id or envelope_conflicts or conflicting_store(detail, store.id):
                    observed_detail(store.id,product_id,'context_unverified',detail_observed_at)
                    result.store_context_verified = False
                    result.price_context_method = None
                    result.warnings.append("Подробная карточка вернула другой товар или магазин.")
                else:
                    title = package_title(result.name, detail)
                    if title is None:
                        observed_detail(store.id,product_id,'variant_unverified',detail_observed_at)
                        return None
                    detail_name = clean(detail.get("name") or detail.get("title"))
                    package = amount_from_name(title)
                    if detail_name and (
                        variant_name_tokens(detail_name, package) != variant_name_tokens(result.name, package)
                    ):
                        observed_detail(store.id,product_id,'variant_unverified',detail_observed_at)
                        result.live_catalog_url = None
                        result.warnings.append("Подробная карточка вернула другой вариант. Показаны данные адресной выдачи.")
                        return result
                    if consistent and matches_store(detail, store.id):
                        result.store_context_verified = True
                    result.evidence_urls.append(detail_url)
                    result.name = title
                    detail_event = None
                    if self.id == 'pyaterochka':
                        actual_title = package_title(detail_name,detail) if detail_name else None
                        if (result.store_context_verified and detail.get('uom') == 'шт' and actual_title
                                and amount_from_name(actual_title) == amount_from_name(title)):
                            detail_event = observed_detail(store.id,product_id,'verified',detail_observed_at,name=actual_title)
                        else:
                            observed_detail(store.id,product_id,'variant_unverified',detail_observed_at)
                    latest_price = ordinary_price(detail.get("prices"))
                    if self.id == 'pyaterochka' and detail_event is None:
                        result.price_context_method = None
                    if latest_price is not None and latest_price > 0:
                        result.price_rub = latest_price
                        result.observed_at = detail_observed_at
                        sale = single_item_sale(detail.get('prices'))
                        result.regular_price_rub = sale[1] if sale else None
                        if self.id == 'pyaterochka' and detail_event is not None:
                            result.price_context_method = 'x5_selected_store_product_detail'
                    elif isinstance(detail.get('prices'), list):
                        # An explicit, unrecognised condition must not inherit a cheap list price.
                        return None
                    result.quantity_promotion = quantity_promotion(detail.get('prices'))
                    latest_stock, latest_availability = stock_signal(detail)
                    if (latest_availability != "unknown" and result.store_context_verified
                            and (self.id != 'pyaterochka' or detail_event is not None)):
                        result.stock = latest_stock
                        result.availability = latest_availability
                        result.stock_observed_at = detail_observed_at
                        result.stock_evidence = "x5_store_detail"
                        if detail_event is not None:
                            observed_stock(anchor, detail, latest_stock, latest_availability,
                                           'detail', detail_url, detail_observed_at)
                    result.nutrition = native_nutrition(detail)
                    if isinstance(detail.get('composition'), str):
                        result.ingredients = clean(detail['composition']) or None
                        result.ingredients_observed_at = detail_observed_at if result.ingredients else None
                    result = finalize_offer(result)
                    if detail_name:
                        attach_x5_label_origin(result, detail.get('_published_label_basis'), detail_url, detail_observed_at)
                    if detail_event is not None and (origin := result.metrics.get('nutrition_observation')):
                        detail_event['basis_source_url'] = origin['basis_source_url']
                        detail_event['nutrition'] = result.nutrition.model_dump(
                            include={'basis','kcal','protein','fat','carbs','fiber'},exclude_none=True)
                    attach_photo(result,detail_id,title,x5_image_urls(detail),detail_observed_at)
            except Exception:
                result.warnings.append("Подробная карточка не получена; использованы цена и наличие текущего поиска. КБЖУ неизвестны.")
            if not result.store_context_verified:
                result.warnings.append("Ответ не подтвердил выбранный магазин.")
            return finalize_offer(result)

        pending = []
        pagination=[]
        from .budget import BudgetExceeded, current_budget
        boundary = (getattr(self, 'continuation_state', None) if self.id == 'pyaterochka'
                    and request.catalog_offset and getattr(self, 'verify_boundary', False) else None)

        def boundary_stop(code, *, stage='boundary', access_failure=None, restart=False):
            return SourceResult(source=self.id, status='partial', stores=nearby, truncated=True,
                error_code=code, browser_evidence={'read_failure':access_failure or {'stage':stage, 'code':code},
                    'failure_scope':'source' if access_failure else 'branch',
                    **({'pagination_restart_store_id':nearby[0].id} if restart else {})},
                message='Продолжение X5 остановлено до принятия нового окна; прежние цены сохранены.')

        if self.id == 'pyaterochka' and request.catalog_offset and getattr(self, 'verify_boundary', False):
            from .ranking import normalized_address
            if not isinstance(boundary, dict) or len(nearby) != 1:
                return boundary_stop('pagination_unverified')
            prior_ids = boundary.get('product_ids')
            prior_offset, prior_limit = boundary.get('offset'), boundary.get('limit')
            if (boundary.get('source') != self.id or boundary.get('query') != request.query
                    or type(prior_offset) is not int or prior_offset < 0
                    or type(prior_limit) is not int or prior_limit != request.per_source_limit
                    or not isinstance(prior_ids, list) or len(prior_ids) != prior_limit
                    or not all(isinstance(sku,str) and re.fullmatch(r'[0-9]+',sku) for sku in prior_ids)
                    or len(set(prior_ids)) != len(prior_ids)
                    or prior_offset + len(prior_ids) != request.catalog_offset
                    or boundary.get('next_offset') != request.catalog_offset):
                return boundary_stop('pagination_unverified')
            previous_store = boundary.get('store') or {}
            store = nearby[0]
            if (previous_store.get('id') != store.id
                    or normalized_address(previous_store.get('address')) != normalized_address(store.address)
                    or any(number(previous_store.get(key)) is None for key in ('latitude','longitude'))
                    or distance(store.latitude,store.longitude,
                                number(previous_store['latitude']),number(previous_store['longitude'])) > 30):
                return boundary_stop('context_unverified')
            if (budget := current_budget.get()) and budget.remaining() < 2:
                return boundary_stop('request_budget')
        for index, store in enumerate(nearby):
            search_url = f"{self.catalog_base}/catalog/v3/stores/{store.id}/search"
            if boundary is not None:
                try:
                    anchor = await self.get(search_url, q=request.query, mode='store',
                        limit=prior_limit, offset=prior_offset, include_restrict='true')
                except BudgetExceeded:
                    return boundary_stop('request_budget')
                except httpx.HTTPStatusError as error:
                    failure = x5_access_failure(error, 'boundary')
                    return boundary_stop(failure['code'] if failure else 'catalog_read_failed', access_failure=failure)
                except (NetworkBlocked, NeedsLogin) as error:
                    failure = x5_access_failure(error, 'boundary')
                    return boundary_stop(failure['code'],access_failure=failure)
                except (httpx.RequestError, TimeoutError):
                    return boundary_stop('catalog_read_failed')
                anchor_rows, verified = store_search_page(anchor,store.id)
                if anchor_rows is None:
                    return boundary_stop('pagination_unverified')
                if not verified:
                    return boundary_stop('context_unverified')
                if [str(row.get('plu') or row.get('id')) for row in anchor_rows] != prior_ids:
                    return boundary_stop('page_changed',restart=True)
            try:
                data = await self.get(search_url, q=request.query, mode="store", limit=request.per_source_limit, offset=request.catalog_offset, include_restrict="true")
            except BudgetExceeded:
                if boundary is not None:
                    return boundary_stop('request_budget',stage='index')
                failures.append(store.id)
                continue
            except (httpx.HTTPStatusError, NetworkBlocked, NeedsLogin) as error:
                failure = x5_access_failure(error,'index')
                if boundary is not None:
                    return boundary_stop(failure['code'] if failure else 'catalog_read_failed',
                                         stage='index', access_failure=failure)
                if self.id == 'pyaterochka' and failure:
                    access_failure = failure
                    remaining = [item.id for item in nearby[index:]]
                    unreadable_stores.extend(remaining)
                    failures.extend(remaining)
                    break
                if failure:
                    access_errors.append(error)
                failures.append(store.id)
                continue
            except Exception:
                failures.append(store.id)
                continue
            search_time = now()
            if self.id == 'pyaterochka':
                found, verified = store_search_page(data,store.id)
                if found is None:
                    if boundary is not None:
                        return boundary_stop('catalog_read_failed',stage='index')
                    failures.append(store.id)
                    unreadable_stores.append(store.id)
                    continue
            else:
                if not isinstance(data,list) and not (isinstance(data,dict)
                        and any(isinstance(data.get(key),(list,dict)) for key in ('products','items','results','data'))):
                    failures.append(store.id)
                    continue
                found = rows(data, ("products", "items", "results", "data"))
                verified = not conflicting_store(data, store.id)
            truncated |= len(found) >= request.per_source_limit
            if boundary is not None and not verified:
                return boundary_stop('context_unverified',stage='index')
            if verified:
                if self.id == 'pyaterochka':
                    anchors = detail_anchors.setdefault(store.id,{})
                    for value in found[:request.per_source_limit]:
                        anchor = x5_detail_anchor(value,store.id,search_time,search_url)
                        if anchor:
                            anchors[anchor['sku']] = anchor
                            quantity, availability = stock_signal(value)
                            observed_stock(anchor, value, quantity, availability, 'search', search_url, search_time)
                pagination.append({'source':self.id,'store':store.model_dump(),'offset':request.catalog_offset,
                    'limit':request.per_source_limit,'next_offset':request.catalog_offset+request.per_source_limit if len(found)>=request.per_source_limit else None,
                    'product_ids':[str(row.get('plu') or row.get('id')) for row in found],
                    'processed_product_ids':[str(row.get('plu') or row.get('id')) for row in found[:request.per_source_limit]],
                    **({'previous_window_verified':True} if boundary is not None else {}), 'query':request.query})
            # The exact-store card has already confirmed this SAP, address and location.
            # A product does not have to repeat the SAP when fetched from its store route.
            # The official card/map supplied a SAP code, address and coordinates;
            # the product endpoint is scoped to that SAP in its path.
            search_identity = True
            for value in found[:request.per_source_limit]:
                pending.append(product(value, store, search_url, verified, search_time, search_identity,
                                       read_label=len(pending) < 12))
        if len(failures) == len(nearby) and access_failure is None:
            if access_errors:
                result = self.failure(access_errors[0])
                result.stores = nearby
                return result
            if unreadable_stores:
                return SourceResult(source=self.id,status='error',error_code='catalog_read_failed',
                    stores=nearby,read_method='access_check',
                    browser_evidence={'unreadable_store_ids':unreadable_stores,
                                      'read_failure':{'stage':'index','code':'catalog_read_failed'}},
                    message='Ответ адресного поиска «Пятёрочки» не содержит проверяемого списка товаров.')
            return SourceResult(source=self.id, status="error", read_method="access_check", stores=nearby,
                message="X5 вернул карточку точки, но не удалось прочитать её поисковую выдачу.")
        offers = [offer for offer in await asyncio.gather(*pending) if offer]
        if self.id == 'pyaterochka':
            for window in pagination:
                store_id = window['store']['id']
                window['x5_detail_anchors'] = detail_anchors.get(store_id,{})
                window['x5_detail_observations'] = detail_observations.get(store_id,{})
                window['x5_stock_observations'] = stock_observations.get(store_id,{})
        messages = []
        evidence = {"pagination": pagination}
        if unreadable_stores:
            evidence['unreadable_store_ids'] = unreadable_stores
        if access_failure is not None:
            code = access_failure["code"]
            for window in pagination:
                window.update(stop_reason=code, read_failure=access_failure)
            evidence.update(read_failure=access_failure, failure_scope="source")
            messages.append("Чтение остановлено после отказа доступа. Полученные адресные цены сохранены.")
        if failures:
            messages.append(f"Не ответили {len(failures)} из {len(nearby)} найденных магазинов.")
        if unmapped:
            messages.append("Часть идентификаторов карты не удалось подтвердить для каталога.")
        if not offers:
            messages.append("Сопоставимых предложений с понятной обычной ценой не получено; неизвестные форматы не интерпретируются как цена.")
        blocked = access_failure is not None and not pagination
        status = "partial" if failures or unmapped or not offers or access_failure else "ok"
        if blocked:
            status = "needs_login" if access_failure["code"] == "needs_login" else "network_blocked"
        return SourceResult(source=self.id,status=status,
                            read_method="access_check" if blocked else "api",
                            error_code=access_failure["code"] if access_failure else None, offers=offers, stores=nearby,
                            catalog_price_evidence=price_evidence,
                            truncated=truncated or bool(access_failure), browser_evidence=evidence, message=" ".join(messages))


class PyaterochkaScoped(ScopedX5Catalog):
    id, name = "pyaterochka", "Пятёрочка"
    catalog_base = "https://5d.5ka.ru/api"
    background_http = True

    async def get(self, url, **params):
        native = getattr(self.t, "x5_json", None)
        if native:
            return await native(url, params=params)
        return await super().get(url, **params)

    async def store_payload(self, request):
        if request.pyaterochka_store:
            selected = request.pyaterochka_store
            card = await self.get(f"{self.catalog_base}/cita/v1/stores/{selected}")
            if not isinstance(card, dict):
                raise ValueError("Invalid store card")
            row = card.get("store", card)
            if not isinstance(row, dict) or self.catalog_store_id(row) != selected:
                raise ValueError("Selected store mismatch")
            from .edadeal import BRANCHES
            if selected in BRANCHES:
                _, lat, lon, _ = BRANCHES[selected]
                actual_lat, actual_lon = number(row.get("lat")), number(row.get("lon"))
                if actual_lat is None or actual_lon is None or distance(lat, lon, actual_lat, actual_lon) > 100:
                    raise ValueError("Selected store location changed")
            return [row]
        north, south, west, east = radius_bounds(request.location.latitude,
            request.location.longitude, request.location.radius_m)
        return await self.get(self.catalog_base + "/cita/v1/stores/map", top_latitude=north,
                              bottom_latitude=south, left_longitude=west, right_longitude=east)


class ChizhikScoped(ScopedX5Catalog):
    id, name = "chizhik", "Чижик"
    catalog_base = "https://app.chizhik.club/delivery/api"

    async def store_payload(self, request):
        return await self.get("https://app.chizhik.club/api/v1/shops")


class PerekrestokAccess(X5Read):
    """A reachability/context guard, deliberately not a fabricated catalog reader.

    The current official catalog cannot be inspected while X5 blocks the normal
    browser here. This class reports that fact; success of this probe alone does
    not mean product prices, availability or a recipient address were verified.
    """
    id, name = "perekrestok", "Перекрёсток"

    async def search(self, request: SearchRequest):
        try:
            await self.get("https://www.perekrestok.ru/api/customer/1.4.1.0/shop/points")
        except Exception as error:
            result = self.failure(error)
            result.read_method = "access_check"
            return result
        return SourceResult(source=self.id, status="partial", read_method="access_check", message="Сайт ответил, но актуальные цена, остаток и выбранный магазин/адрес доставки ещё не подтверждены. Этот адаптер проверяет доступность; товары в сравнение не добавляются.")
