from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from email.utils import parsedate_to_datetime
import json
from math import isfinite
import re
import time
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from .budget import BudgetClient, BudgetExceeded
from .diagnostics import failure
from .market import canonical_text

from .models import Nutrition, Offer, SearchRequest, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .offer_state import DIXY_SITE_PURCHASE_EVIDENCE, DIXY_SITE_PURCHASE_SCOPE
from .ranking import normalized_address, relevance
from .store_hours import dixy_hours


BASE = "https://dixy.ru"
AJAX = BASE + "/ajax/ajax.php"
SUGGESTIONS = BASE + "/ajax/json.php"
STORE_MAP = BASE + "/ajax/stores-json.php"
FALLBACK_NOTE = "Доступны только поисковые подсказки сайта (до 4 товаров на магазин), не полный каталог; постраничный каталог сейчас отвечает 403."

INDEX = "https://sort.diginetica.net/search"
INDEX_PAGE_SIZE = 10
INDEX_KEY = "97PGH0KXFA"  # Public site key, published in cdn.diginetica.net/2164/client.js.
LIMIT_NOTE = "Постраничный поиск Дикси; цены перечитываются по точным артикулам для выбранного магазина. Индекс сети сам по себе не подтверждает цену или наличие."
WEIGHT_UNITS = {'кг': 'kg', 'г': 'g', 'л': 'l', 'мл': 'ml'}
ACCESS_STOPS = {'access_check', 'needs_login', 'http_forbidden', 'rate_limited'}


def dixy_article_anchor(value):
    """Keep only the official article and complete bounded product title."""
    if not isinstance(value, dict) or type(value.get('id')) not in (str, int):
        return None
    sku = str(value['id'])
    name = value.get('name')
    if (not re.fullmatch(r'(?:ЦТ)?[A-Za-z0-9]{1,24}', sku)
            or not isinstance(name, str) or not 1 <= len(name) <= 500):
        return None
    name = clean(name)
    return {'id': sku, 'name': name} if name else None


def dixy_retry_discovery(anchors):
    """Saved identity targets are independent of today's mutable search index."""
    if anchors is None or anchors == []:
        return None
    if not isinstance(anchors, list):
        raise ValueError('Неверные сохранённые артикулы Дикси')
    picked = [dixy_article_anchor(value) for value in anchors]
    if any(value is None for value in picked) or len({value['id'] for value in picked}) != len(picked):
        raise ValueError('Неверные сохранённые артикулы Дикси')
    return {'products': picked, 'offset': 0, 'limit': len(picked), 'total': len(picked),
            '_saved_article_retry': True}


def dixy_unresolved_anchors(discovery, attempted, unresolved):
    if discovery.get('_saved_article_retry'):
        return {}
    wanted = set(attempted).intersection(unresolved)
    return {anchor['id']: anchor for row in discovery['products']
            if (anchor := dixy_article_anchor(row)) is not None and anchor['id'] in wanted}


def index_page(data, offset, limit):
    if not isinstance(data, dict) or not isinstance(data.get('products'), list):
        raise ValueError('Дикси: неверный поисковый индекс')
    total = data.get('totalHits')
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise ValueError('Дикси: неизвестен размер поисковой выдачи')
    products = data['products']
    if len(products) > limit or len({str(x.get('id')) for x in products if isinstance(x, dict)}) != len(products):
        raise ValueError('Дикси: неверная страница индекса')
    if (not products and offset < total) or (products and offset + len(products) > total):
        raise ValueError('Дикси: число строк страницы не совпадает с размером индекса')
    for row in products:
        # The native index also publishes alphanumeric articles (10J0077073).
        # Keep URL/query delimiters forbidden; the actual native product must
        # still match both the complete article suffix and package title.
        if (not isinstance(row, dict) or not re.fullmatch(r'(?:ЦТ)?[A-Za-z0-9]{1,24}', str(row.get('id', '')))
                or not isinstance(row.get('name'), str) or not row['name'].strip()):
            raise ValueError('Дикси: неподтверждённый артикул индекса')
    return {'products': products, 'offset': offset, 'limit': limit, 'total': total, 'observed_at': now()}


def article_code(index_id):
    article = str(index_id).lower()
    return 'tst' + article[2:] if article.startswith('цт') else article


def linked_article(row):
    link = row.get('url')
    if not isinstance(link, str):
        return None
    try:
        target = urlsplit(urljoin(BASE, link))
    except ValueError:
        return None
    if target.scheme != 'https' or target.netloc != 'dixy.ru':
        return None
    match = re.fullmatch(r'/product/[^/]+-([a-z0-9]{1,24})/?', target.path.lower())
    return match[1] if match else None


def matches_article(row, candidate):
    # The search can return suggestions for a failed exact article. Bind the
    # published link and the name, and require agreement with an explicit XML ID.
    article = article_code(candidate['id'])
    xml_id = row.get('xml_id')
    return (linked_article(row) == article
            and (xml_id is None or article_code(xml_id) == article)
            and canonical_text(clean(row.get('title'))) == canonical_text(clean(candidate['name'])))


def same_address(first: str | None, second: str | None) -> bool:
    # Read-back must name the same building; never infer context from the POST.
    def key(value):
        return re.sub(r"\s+", " ", clean(value).lower().replace("ё", "е")).strip()
    return bool(first and second and key(first) == key(second))


def split_store_contexts(stores):
    """Keep only locator entries that an address-only card can identify."""
    ids_by_address = defaultdict(set)
    points_by_id = defaultdict(list)
    for store in stores:
        ids_by_address[normalized_address(store.address)].add(store.id)
        points_by_id[store.id].append(store)
    unique, ambiguous = [], []
    for points in points_by_id.values():
        first = points[0]
        address = normalized_address(first.address)
        conflict = (not address or len(ids_by_address[address]) != 1
                    or any(normalized_address(p.address) != address
                           or distance(first.latitude, first.longitude, p.latitude, p.longitude) > 30
                           for p in points[1:]))
        (ambiguous if conflict else unique).append(first)
    return unique, ambiguous


def card_category(row):
    category = row.get('section_id')
    if type(category) in (str, int) and re.fullmatch(r'[0-9]{1,16}', str(category)) and int(category) > 0:
        return str(category)
    return None


def category_name(value):
    return (clean(value) or None) if isinstance(value, str) else None


def card_store_address(row):
    store = row.get('store')
    address = store.get('storeAddress') if isinstance(store, dict) else None
    return address if isinstance(address, str) else None


def addressed_categories(store, products):
    """Count category links from exact store cards, even when the price is unreadable."""
    categories = {}
    for row in products:
        article = row.get('_network_article')
        if not article or not same_address(card_store_address(row), store.address):
            continue
        category = card_category(row)
        categories[article] = [category] if category else []
    return categories


def weighted_card(row):
    return any(clean(row.get(key)).casefold() in WEIGHT_UNITS for key in ('symbol', 'realSymbol'))


def card_order_step(row):
    unit = clean(row.get('symbol')).casefold()
    if unit not in WEIGHT_UNITS or clean(row.get('realSymbol')).casefold() != unit:
        return None
    ratio, real_ratio = row.get('ratio'), row.get('realRatio')
    if type(ratio) in (int, float) and type(real_ratio) in (int, float) and ratio == real_ratio and 0 < ratio < float('inf'):
        return {'quantity':ratio, 'unit':WEIGHT_UNITS[unit]}
    return None


def card_nutrition(row):
    from .dixy_detail_fields import dixy_nutrition

    article = row.get('xml_id')
    if article and linked_article(row) == article_code(article):
        return dixy_nutrition(row.get('renderedProps'))
    return None


def card_price_gap(row):
    if row.get('hidePrice') is True:
        return 'price_hidden'
    if (number(row.get('priceSimple')) or 0) <= 0:
        return 'numeric_price_missing'
    if weighted_card(row):
        return 'weighted_price_unverified'
    return None


def addressed_card_observations(store, products):
    """Keep independent fields even if the price is hidden or its unit is ambiguous."""
    from .dixy_detail_fields import dixy_photo_urls

    cards = {}
    for row in products:
        article = dixy_article_anchor({'id':row.get('_network_article'), 'name':row.get('title')})
        address = card_store_address(row)
        if article is None or not matches_article(row, article) or not same_address(address, store.address):
            continue
        can_buy = row.get('canBuy')
        card = {'sku':article['id'], 'store_id':store.id, 'store_address':address, 'exact_name':article['name'],
                'observed_at':row['_observed_at'], 'website_buyable':can_buy if type(can_buy) is bool else None}
        product_id = row.get('id')
        if type(product_id) in (str,int) and re.fullmatch(r'[1-9][0-9]*',str(product_id)):
            card['product_id'] = str(product_id)
            card['url'] = urlsplit(urljoin(BASE,row['url']))._replace(query='',fragment='').geturl()
        if category := card_category(row):
            card['category_id'] = category
            if label := category_name(row.get('section')):
                card['category_name'] = label
        if reason := card_price_gap(row):
            card['price_gap'] = reason
        if step := card_order_step(row):
            card['order_step'] = step
        if nutrition := card_nutrition(row):
            card['nutrition'] = nutrition
        if photos := dixy_photo_urls(row):
            card['photo_candidates'] = photos[:6]
        cards[article['id']] = card
    return cards


def addressed_read_state(priced, cards, wrong, failed):
    if priced:
        return 'offers'
    if cards:
        return 'prices_unverified'
    if wrong:
        return 'context_mismatch'
    return 'unavailable' if failed else 'prices_unverified'


def index_without_addressed_cards(evidence):
    pages = [row for row in evidence.get('pagination', [])
             if isinstance(row,dict) and row.get('sales_channel',row.get('channel')) in {'dixy_http_store','dixy_web_store'}
             and row.get('scope')=='network_index_then_store_article_prices'
             and (row.get('product_ids') or row.get('pages_read') or row.get('total_index_hits')==0)]
    return bool(pages) and all(not row.get('dixy_card_observations')
        and set(row.get('product_ids',())) <= set(row.get('unresolved_product_ids',())) for row in pages)


def article_failure(rows, exact, candidate, store):
    if not exact:
        article = article_code(candidate['id'])
        linked = [row for row in rows if linked_article(row) == article]
        if any(row.get('xml_id') is not None and article_code(row['xml_id']) != article for row in linked):
            return 'article_identity_conflict'
        if linked:
            return 'variant_mismatch'
        if not rows:
            return 'empty_article_response'
        if any((other := linked_article(row)) and
               (row.get('xml_id') is None or article_code(row['xml_id']) == other) and
               same_address(card_store_address(row), store.address) for row in rows):
            return 'other_articles_for_selected_store'
        return 'suggestions_store_context_unverified'
    if len(exact) != 1:
        return 'ambiguous_card'
    row, = exact
    if not same_address(card_store_address(row), store.address):
        return 'store_context_unverified'
    return card_price_gap(row) or 'card_unverified'


def price_retry_evidence(discovery, attempted, unresolved, reasons, failed, *, card_observations=None):
    offset = discovery['offset']
    end = offset + len(discovery['products'])
    result = {'attempted_ids': attempted, 'unresolved_ids': unresolved,
              'next_offset': offset if failed else end if end < discovery['total'] else None, 'stop_reason': failed}
    if unresolved:
        result['unresolved_reasons'] = {sku:reasons[sku] for sku in unresolved}
        result['reasons'] = dict(Counter(result['unresolved_reasons'].values()))
    if card_observations:
        result['dixy_card_observations'] = card_observations
    if not discovery.get('_saved_article_retry'):
        if anchors := dixy_unresolved_anchors(discovery, attempted, unresolved):
            result['dixy_article_anchors'] = anchors
        if discovery.get('observed_at'):
            result['index_observed_at'] = discovery['observed_at']
    return result


def article_read_error(error):
    if isinstance(error, httpx.HTTPStatusError):
        return {401:'access_check', 403:'http_forbidden', 429:'rate_limited'}.get(
            error.response.status_code, 'rate_limited' if error.response.headers.get('Retry-After') else 'temporary')
    if isinstance(error, BudgetExceeded):
        return 'request_budget'
    if isinstance(error, ValueError):
        return 'schema_changed'
    if isinstance(error, (httpx.RequestError, asyncio.TimeoutError)):
        return failure(error)[0]
    return 'article_read_failed'


def read_failure_details(error, stage):
    details = {'stage':stage, 'code':article_read_error(error)}
    if isinstance(error, httpx.HTTPStatusError):
        details['http_status'] = error.response.status_code
        if retry := error.response.headers.get('Retry-After'):
            try:
                clock = time.time()
                stamp = clock + int(retry) if retry.isascii() and retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
                if isfinite(stamp) and stamp > clock:
                    details['retry_after'] = stamp
            except (OverflowError, OSError, TypeError, ValueError):
                pass
    return details


def catalog_response(response):
    response.raise_for_status()
    if response.headers.get('Retry-After'):
        raise httpx.HTTPStatusError('Чтение каталога Дикси приостановлено источником',
                                   request=response.request, response=response)
    return response


def pause_access(queue, details):
    if queue is not None and details and details.get('code') in ACCESS_STOPS:
        from .catalog_queue import CURSOR_FAILURE_COOLDOWN

        until = max(time.time() + CURSOR_FAILURE_COOLDOWN, details.get('retry_after', 0))
        queue.pause_source('dixy', until)


def requested_store_missing(store_id, *, method='api', directory_status=None):
    return SourceResult(source='dixy', status='partial', read_method=method, truncated=True,
                        error_code='store_context_unverified',
                        browser_evidence={'selected_store_id':store_id, 'store_map_status':directory_status},
                        message='Выбранный филиал Дикси не подтверждён официальным справочником в радиусе поиска.')


def product_detail(text, product_id, article):
    """Read only the site's product initializer, not recommendations or metadata."""
    expected = article_code(article)
    products = []
    decoder = json.JSONDecoder()
    for match in re.finditer(r'module\.initElementData\(\s*(?=\{)', text):
        try:
            data, _ = decoder.raw_decode(text, match.end())
        except ValueError:
            continue
        if (str(data.get('id')) == product_id and data.get('xml_id') and article_code(data['xml_id']) == expected
                and linked_article(data) == expected):
            products.append(data)
    return products[0] if products and all(row == products[0] for row in products) else None


class Dixy:
    id, name = "dixy", "Дикси"

    def __init__(self, transport):
        self.t = transport
        self.price_retry_ids = None
        self.price_retry_anchors = None

    def _client(self):
        # Every store gets its own anonymous session. Do not share a mutable
        # selected store, the user's account, or browser cookies across searches.
        return BudgetClient(base_url=BASE, follow_redirects=True,
                                 timeout=httpx.Timeout(18, connect=8),
                                 headers={"User-Agent": "Mozilla/5.0 PersonalGroceryFinder/0.1",
                                          "Accept-Language": "ru-RU,ru;q=0.9",
                                          "Cache-Control": "no-cache", "Pragma": "no-cache"})

    @staticmethod
    def _store(raw: dict, req: SearchRequest) -> Store | None:
        position = raw.get("geometry", {}).get("coordinates", [])
        if len(position) != 2:
            return None
        # Official getSelfPoints uses [latitude, longitude], unlike GeoJSON.
        lat, lon = number(position[0]), number(position[1])
        props = raw.get("properties", {})
        address = clean(props.get("balloonContentBody"))
        store_id = raw.get("id") or props.get("id")
        if lat is None or lon is None or not store_id or not address:
            return None
        return Store(id=str(store_id), name=clean(props.get("balloonContentHeader")) or "Дикси",
                     address=address, latitude=lat, longitude=lon,
                     opening_hours=dixy_hours(clean(props.get("balloonContentFooter"))) if "москва" in address.lower() else None,
                     distance_m=distance(req.location.latitude, req.location.longitude, lat, lon))

    async def _index(self, req, offset=0, limit=INDEX_PAGE_SIZE):
        async with self._client() as client:
            response = await client.get(INDEX, params={'st': req.query, 'apiKey': INDEX_KEY,
                'fullData': 'true', 'withSku': 'false', 'size': limit, 'offset': offset})
            return index_page(catalog_response(response).json(), offset, limit)

    async def index_boundary_matches(self, req, cursor):
        offset = cursor['next_offset']
        tail = [str(sku) for sku in cursor.get('product_ids', [])[-min(offset, 3):]] if offset else []
        if not tail:
            return True
        anchor = await self._index(req, offset-len(tail), len(tail))
        return [str(row['id']) for row in anchor['products']] == tail

    async def _offers(self, store: Store, req: SearchRequest, *, delivery=False, discovery=None):
        price_retry = self.price_retry_ids is not None or bool(self.price_retry_anchors)
        candidates = discovery['products'] if discovery is not None else [None]
        if self.price_retry_ids is not None:
            candidates = [row for row in candidates if str(row['id']) in self.price_retry_ids]
            if not candidates:
                return [], 0, 0, price_retry_evidence(discovery, [], [], {}, None), []
        async with self._client() as client:
            products, attempted, failures = [], [], {}
            read_failure = None
            candidate = None
            note = LIMIT_NOTE if discovery is not None else FALLBACK_NOTE
            stage = 'store_session'
            try:
                catalog_response(await client.get("/"))
                coords = (f"{req.location.latitude},{req.location.longitude}" if delivery
                          else f"{store.latitude},{store.longitude}")
                stage = 'store_selection'
                response = await client.post("/ajax/ajax.php", data={
                    "action": "saveStore", "isDelivery": "true" if delivery else "false",
                    "store_id": store.id, "coords": coords,
                    "address": req.location.address if delivery else store.address,
                })
                catalog_response(response)
                # saveStore may return whitespace. The product response verifies the address.
                stage = 'article'
                for candidate in candidates:
                    params = {"block": "quickSearch", "searchQuery": candidate['id'] if candidate else req.query}
                    if attempted:
                        await asyncio.sleep(.25)
                    response = await client.get("/ajax/json.php", params=params)
                    data = catalog_response(response).json()
                    if not isinstance(data, dict):
                        raise ValueError('Дикси: неверный ответ артикула')
                    # The official no-match shape echoes the article and retains the template.
                    rows = data.get('products')
                    if (rows is None and 'products' not in data and data.get('query') == params['searchQuery']
                            and isinstance(data.get('hasCategories'), bool) and isinstance(data.get('template'), str)):
                        rows = []
                    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                        raise ValueError('Дикси: неверный ответ артикула')
                    observed = now()
                    evidence = SUGGESTIONS + "?" + urlencode(params)
                    matched = [row for row in rows if candidate is None or matches_article(row, candidate)]
                    if candidate:
                        failures[str(candidate['id'])] = article_failure(rows, matched, candidate, store)
                        if len(matched) != 1:
                            matched = []
                    products.extend(dict(row, _observed_at=observed, _evidence=evidence,
                                         _network_article=str(candidate['id']) if candidate else None) for row in matched)
                    if candidate:
                        attempted.append(str(candidate['id']))
            except (httpx.HTTPError, ValueError, BudgetExceeded) as error:
                if discovery is None:
                    raise
                read_failure = read_failure_details(error,stage)
                if (discovery.get('_saved_article_retry') and stage == 'article' and candidate is not None
                        and str(candidate['id']) not in attempted
                        and read_failure['code'] in {'temporary', 'schema_changed', 'catalog_read_failed'}):
                    read_failure['article_id'] = str(candidate['id'])
            failed = read_failure['code'] if read_failure else None
            state = None
            if discovery is not None:
                offers, wrong, weighted, unresolved, categories, price_evidence = self.article_page_offers(
                    store, req, products, attempted, delivery=delivery, note=note, exact_retry=price_retry)
                if price_retry:
                    cards = addressed_card_observations(store, products) if not delivery else None
                    retry = price_retry_evidence(discovery, attempted, unresolved, failures, failed,
                                                 card_observations=cards)
                    if read_failure:
                        retry['read_failure'] = read_failure
                    return [offer for offer in offers if offer.store_context_verified], wrong, weighted, retry, price_evidence
                end = discovery['offset'] + len(attempted)
                more = bool(candidates) and (len(attempted) < len(candidates) or end < discovery['total'])
                state = {'source': self.id, 'store': store.model_dump(), 'query': req.query,
                    'fulfillment': 'delivery_candidate' if delivery else 'pickup',
                    'sales_channel': 'dixy_delivery_index' if delivery else 'dixy_http_store',
                    'next_offset': end if more else None, 'offset': discovery['offset'], 'limit': discovery['limit'],
                    'total_index_hits': discovery['total'], 'product_ids': attempted,
                    'unresolved_product_ids': unresolved, 'sku_categories': categories,
                    'dixy_article_anchors': dixy_unresolved_anchors(discovery, attempted, unresolved),
                    'unresolved_reasons': {sku:failures[sku] for sku in unresolved}, 'stop_reason': failed,
                    'index_observed_at': discovery['observed_at'],
                    'scope': 'network_index_then_store_article_prices'}
                if not delivery:
                    state['dixy_card_observations'] = addressed_card_observations(store, products)
                if read_failure:
                    state['read_failure'] = read_failure
                    state['pages_read'] = int(bool(attempted))
                return offers, wrong, weighted, state, price_evidence
            return (*self.parse_offers(store, req, products, delivery=delivery, note=note), state, [])

    @staticmethod
    def article_page_offers(store, req, products, attempted, *, delivery=False, note=LIMIT_NOTE, exact_retry=False):
        offers, wrong, weighted = Dixy.parse_offers(store, req, products, delivery=delivery,
                                                   note=note, apply_query=False)
        confirmed = {o.metrics['catalog_read']['network_index_article']:o for o in offers
                     if o.store_context_verified and 'network_index_article' in o.metrics.get('catalog_read', {})}
        unresolved = [sku for sku in attempted if sku not in confirmed]
        visible = [o for o in offers if exact_retry or relevance(o, req)][:req.per_source_limit]
        visible_objects = {id(o) for o in visible}
        price_evidence = [] if delivery else [o for o in confirmed.values() if id(o) not in visible_objects]
        return visible, wrong, weighted, unresolved, addressed_categories(store, products), price_evidence

    @staticmethod
    def parse_offers(store, req, products, *, delivery=False, note=FALLBACK_NOTE, apply_query=True):
        from .dixy_detail_fields import dixy_photo_urls
        from .product_media import attach_photo
        offers, mismatches, weighted = [], 0, 0
        for raw in products[:req.per_source_limit] if apply_query else products:
            if not isinstance(raw, dict):
                continue
            price = number(raw.get("priceSimple"))
            name = clean(raw.get("title"))
            product_id = raw.get("id")
            if raw.get("hidePrice") is True or not price or price <= 0 or not name or not product_id:
                continue
            if weighted_card(raw):
                # The meaning of priceSimple for variable-weight products
                # has not been verified. Do not invent a price per kg.
                weighted += 1
                continue
            selected_address = card_store_address(raw)
            verified = same_address(selected_address, store.address)
            can_buy = raw.get("canBuy")
            evidence = {}
            if verified and raw.get('_network_article'):
                evidence['network_index_article'] = raw['_network_article']
            if verified and type(can_buy) is bool:
                evidence['website_buyable'] = can_buy
            category = card_category(raw) if verified else None
            if category:
                evidence['category_id'] = category
                evidence['category_scope'] = 'addressed_product_card'
                if label := category_name(raw.get('section')):
                    evidence['category_name'] = label
            amount, unit = amount_from_name(name)
            warnings = [note, "Точный остаток неизвестен; canBuy отражает доступность покупки на сайте выбранного магазина."]
            if not verified:
                mismatches += 1
                warnings.append("Сайт не подтвердил запрошенный магазин в карточке; цена и наличие требуют проверки.")
            if delivery:
                warnings.append("Адрес магазина подтверждается отдельно от покрытия доставкой: адрес получателя, стоимость и минимум доставки не подтверждены.")
            field_amount, field_unit = amount_from_name(clean(raw.get("weight")))
            if amount and field_amount and (field_amount != amount or field_unit != unit):
                warnings.append("Масса в названии отличается от технического поля weight; для сравнения использована явно указанная в названии упаковка.")
            # Some weight fields include the package itself (e.g. 200 g in
            # the label versus 240 g in weight); never replace label mass.
            if amount is None and field_amount:
                warnings.append("Масса нетто не указана в названии; техническое поле weight не используется для цены за кг.")
            badges = " ".join(clean(b.get("title")) for b in raw.get("badges", []) if isinstance(b, dict)).lower()
            metrics = {'catalog_read': evidence} if evidence else {}
            if verified and not delivery and type(can_buy) is bool and (article := linked_article(raw)):
                metrics['catalog_availability'] = {'scope':DIXY_SITE_PURCHASE_SCOPE, 'evidence':DIXY_SITE_PURCHASE_EVIDENCE,
                    'can_buy':can_buy, 'sku':str(product_id), 'article':article, 'store_id':store.id,
                    'store_address':selected_address, 'observed_at':raw['_observed_at'], 'physical_stock_verified':False}
            label = card_nutrition(raw)
            if label is not None:
                label_url = urlsplit(urljoin(BASE, raw['url']))._replace(query='', fragment='').geturl()
                metrics['nutrition_observation'] = {'scope': 'general_product_detail',
                                                    'observed_at': raw['_observed_at'], 'cache_hit': False,
                                                    'source_url': label_url}
            offer = finalize_offer(Offer(
                id=str(product_id), source=Dixy.id, name=name, price_rub=price,
                regular_price_rub=number(raw.get("oldPriceSimple")) if raw.get("crossPrice") is not False else None,
                requires_loyalty="карт" in badges, amount=amount, amount_unit=unit,
                url=urljoin(BASE, raw.get("url") or "/catalog/"), store=store,
                store_context_verified=verified, availability='unknown', stock=None,
                price_context_method='dixy_http_address_card' if verified and not delivery else None,
                metrics=metrics, nutrition=Nutrition(**(label or {})),
                fulfillment="delivery_candidate" if delivery else "pickup",
                observed_at=raw["_observed_at"], evidence_urls=[raw["_evidence"], AJAX], warnings=warnings,
            ))
            attach_photo(offer, product_id, name, dixy_photo_urls(raw), offer.observed_at)
            if not apply_query or relevance(offer, req):
                offers.append(offer)
        return offers, mismatches, weighted

    async def search(self, req: SearchRequest) -> SourceResult:
        # A private, explicitly enabled transport replaces blocked plain HTTP.
        # It only reads native catalog routes and never opens a user window.
        runtime = getattr(self.t, 'runtime', None)
        config_path = runtime / 'background-dixy.json' if runtime else None
        continuation = getattr(self, 'continuation_state', None)
        target = req.dixy_store_id
        if target and continuation and target != str(continuation['store']['id']):
            return requested_store_missing(target)
        try:
            saved_discovery = dixy_retry_discovery(self.price_retry_anchors)
        except ValueError:
            return SourceResult(source=self.id, status='partial', truncated=True, error_code='article_anchor_unverified',
                                message='Сохранённые точные артикулы Дикси не прошли проверку.')
        if saved_discovery is not None and not continuation:
            return SourceResult(source=self.id, status='partial', truncated=True, error_code='store_context_unverified',
                                message='Для повтора точных артикулов требуется сохранённый контекст филиала.')
        price_retry_mode = self.price_retry_ids is not None or saved_discovery is not None
        from .catalog_queue import CatalogQueue, cursor_channel
        queue = CatalogQueue(runtime) if runtime and (runtime / 'catalog-queue.sqlite3').is_file() else None
        if queue and (pause := queue.source_retry_after(self.id)) > time.time():
            return SourceResult(source=self.id,status='partial',truncated=True,error_code='backoff',
                                browser_evidence={'retry_after':pause,'failure_scope':'source'})
        if config_path and config_path.is_file() and (not continuation or cursor_channel(continuation)=='dixy_web_store'):
            import json
            config = json.loads(config_path.read_text())
            if config.get('enabled'):
                from .dixy_native import DixyNative
                reader = DixyNative(self.t)
                reader.continuation_state = getattr(self, 'continuation_state', None)
                reader.price_retry_ids = self.price_retry_ids
                reader.price_retry_anchors = self.price_retry_anchors
                result = await reader.search(req)
                pause_access(queue, result.browser_evidence.get('read_failure'))
                return result
        async with self._client() as client:
            try:
                catalog_response(await client.get("/"))
                response = catalog_response(await client.post("/ajax/ajax.php", data={"action": "getSelfPoints"}))
            except httpx.HTTPStatusError as error:
                details = read_failure_details(error, 'store_directory')
                if details['code'] not in ACCESS_STOPS:
                    raise
                pause_access(queue, details)
                return SourceResult(source=self.id, status='partial', truncated=True, error_code=details['code'],
                    browser_evidence={'read_failure':details,'failure_scope':'source'},
                    message='Источник приостановил чтение справочника филиалов Дикси.')
            raw_stores = response.json()
            if not isinstance(raw_stores, list):
                raise ValueError("Дикси: неверный формат магазинов")
            all_stores = [store for raw in raw_stores if isinstance(raw, dict) and (store := self._store(raw, req))]
            pickup_ids = {store.id for store in all_stores}
            map_status = 'not_checked'
            if req.catalog_only or target:
                try:
                    listing = catalog_response(await client.get(STORE_MAP))
                    map_stores = listing.json()
                    if not isinstance(map_stores, list):
                        raise ValueError('Дикси: неверный формат карты магазинов')
                    all_stores.extend(store for raw in map_stores
                                      if isinstance(raw, dict) and (store := self._store(raw, req)))
                    map_status = 'read'
                except (httpx.HTTPError, ValueError, BudgetExceeded) as error:
                    details = read_failure_details(error, 'store_map')
                    if details['code'] in ACCESS_STOPS:
                        pause_access(queue, details)
                        return SourceResult(source=self.id, status='partial', truncated=True,
                            error_code=details['code'],
                            browser_evidence={'read_failure': details, 'failure_scope': 'source'},
                            message='Источник приостановил чтение карты филиалов Дикси; поиск товаров остановлен.')
                    map_status = 'unconfirmed'
            all_stores.sort(key=lambda s: s.distance_m)
            scoped_stores, ambiguous = split_store_contexts(all_stores)
            stores = [s for s in scoped_stores if s.distance_m <= req.location.radius_m]
            ambiguous = [s for s in ambiguous if s.distance_m <= req.location.radius_m]
            if target:
                stores = [s for s in stores if s.id == target]
                ambiguous = [s for s in ambiguous if s.id == target]
            if continuation:
                ambiguous = [s for s in ambiguous if s.id == str(continuation['store']['id'])]
            context_checks = [dict(store_id=s.id, address=s.address, state='context_mismatch',
                                   sales_channel='direct', observed_at=now()) for s in ambiguous]
            delivery = (not target and not stores and not ambiguous
                        and (not continuation or cursor_channel(continuation)=='dixy_delivery_index'))
            if delivery:
                response = await client.post("/ajax/ajax.php", data={
                    "action": "getNearestStore", "lat": str(req.location.latitude),
                    "lon": str(req.location.longitude), "isDelivery": "true",
                })
                response.raise_for_status()
                raw = response.json()
                if isinstance(raw, dict) and raw.get("ID") and raw.get("ADDRESS"):
                    store_id = str(raw["ID"])
                    selected_store = next((s for s in scoped_stores if s.id == store_id), None)
                    if selected_store:
                        stores = [selected_store]
                    elif not any(s.id == store_id for s in all_stores):
                        stores = [Store(id=store_id, name=self.name, address=clean(raw["ADDRESS"]))]
        if not stores:
            if ambiguous:
                return SourceResult(source=self.id, status='partial', stores=ambiguous, truncated=True,
                                    error_code='store_context_unverified',
                                    browser_evidence={'branches':context_checks, 'store_map_status':map_status},
                                    message='Адрес карточки не различает записи филиалов в официальном локаторе.')
            if target:
                return requested_store_missing(target, directory_status=map_status)
            return SourceResult(source=self.id, status="partial", stores=all_stores[:3],
                                error_code='store_context_unverified' if continuation else None,
                                truncated=True, browser_evidence={'store_map_status':map_status},
                                message=LIMIT_NOTE + " Магазины рядом и доставка не подтверждены.")
        if continuation:
            previous = Store.model_validate(continuation['store'])
            stores = [s for s in stores if s.id == previous.id and same_address(s.address, previous.address)
                      and all(v is not None for v in (s.latitude, s.longitude, previous.latitude, previous.longitude))
                      and distance(s.latitude, s.longitude, previous.latitude, previous.longitude) <= 30]
            if not stores:
                return SourceResult(source=self.id, status='partial', stores=ambiguous, error_code='store_context_unverified',
                                    browser_evidence={'branches':context_checks},
                                    message='Контекст филиала Дикси изменился; продолжение остановлено.')
        discovery = saved_discovery
        try:
            if (continuation and not price_retry_mode and getattr(self, 'verify_boundary', False)
                    and not await self.index_boundary_matches(req, continuation)):
                return SourceResult(source=self.id,status='partial',error_code='page_changed',stores=stores,
                                    browser_evidence={'pagination_restart_store_id':stores[0].id})
            if discovery is None:
                discovery = await self._index(req, continuation['next_offset'] if continuation else 0,
                                              continuation['limit'] if continuation else INDEX_PAGE_SIZE)
            if (continuation and not price_retry_mode
                    and continuation.get('total_index_hits') not in (None, discovery['total'])):
                return SourceResult(source=self.id,status='partial',error_code='page_changed',stores=stores,
                    browser_evidence={'pagination_restart_store_id':stores[0].id,
                                      'pagination_restart_total':discovery['total']})
        except (httpx.HTTPError, ValueError, BudgetExceeded) as error:
            details = read_failure_details(error,'index')
            code = details['code']
            denied = code in ACCESS_STOPS
            if denied or continuation or target:
                pause_access(queue, details)
                return SourceResult(source=self.id, status='partial',
                                    error_code=code if denied or code=='request_budget' else 'index_unverified',
                                    browser_evidence={'read_failure':details,
                                                      'failure_scope':'source' if denied else 'branch'},
                                    message='Следующая страница индекса Дикси не прочитана; старые цены сохранены.')
            if isinstance(error, BudgetExceeded):
                raise
        semaphore = asyncio.Semaphore(3)
        async def read(store):
            async with semaphore:
                found, wrong, skipped, state, price_evidence = await self._offers(
                    store, req, delivery=delivery, discovery=discovery)
                if target:
                    found = [offer for offer in found if offer.store_context_verified]
                if not delivery and store.id not in pickup_ids:
                    for offer in (*found, *price_evidence):
                        if offer.store_context_verified:
                            offer.evidence_urls.append(STORE_MAP)
                            offer.metrics.setdefault('catalog_read', {})['directory'] = 'official_store_map'
                            offer.warnings.append('Филиал из официальной карты. Оформление самовывоза не подтверждено.')
                return found, wrong, skipped, state, price_evidence
        results = await asyncio.gather(*(read(s) for s in stores), return_exceptions=True)
        offers, failures, partial_reads, mismatches, weighted = [], 0, 0, 0, 0
        pagination, price_retry = [], None
        access_failure = None
        catalog_price_evidence = []
        for store, result in zip(stores, results):
            if isinstance(result, BaseException):
                failures += 1
                if price_retry_mode:
                    price_retry = price_retry_evidence(discovery, [], [], {}, article_read_error(result))
                continue
            found, wrong, skipped, state, price_evidence = result
            catalog_price_evidence.extend(price_evidence)
            if state:
                failure_details = state.get('read_failure')
                if failure_details and failure_details['code'] in ACCESS_STOPS:
                    access_failure = failure_details
                    pause_access(queue, access_failure)
                if not price_retry_mode:
                    pagination.append(state)
                    if not delivery:
                        verification = addressed_read_state(
                            any(o.store_context_verified for o in found) or price_evidence,
                            state.get('dixy_card_observations'),wrong,state.get('stop_reason'))
                        context_checks.append(dict(store_id=store.id,address=store.address,state=verification,
                            sales_channel='direct',observed_at=now(),
                            directory='official_pickup_directory' if store.id in pickup_ids else 'official_store_map'))
                else:
                    price_retry = state
                if state.get("stop_reason"):
                    if state.get("product_ids") or state.get("attempted_ids"):
                        partial_reads += 1
                    else:
                        failures += 1
            offers.extend(found)
            mismatches += wrong
            weighted += skipped
        message = ('Повторная проверка сохранённых точных артикулов выбранного филиала; текущий сетевой индекс не перечитывался.'
                   if saved_discovery is not None else LIMIT_NOTE if discovery is not None else FALLBACK_NOTE)
        if discovery is not None and saved_discovery is None:
            unresolved = sum(len(p["unresolved_product_ids"]) for p in pagination)
            message += f" В индексе сети найдено {discovery['total']} записей; это не ассортимент филиала. Не подтверждены при чтении артикула: {unresolved}."
        if delivery:
            message += " Доставка на домашний адрес не подтверждена; только кандидат для проверки."
        if mismatches:
            message += f" Другой или неподтверждённый магазин у {mismatches} товаров."
        if failures:
            message += f" Филиалы без прочитанного ответа каталога: {failures}."
        if partial_reads:
            message += f" Филиалы с частично прочитанной выдачей: {partial_reads}."
        if weighted:
            message += f" Весовые товары с непроверенной базой цены пропущены: {weighted}."
        return SourceResult(source=self.id, status="partial" if offers or failures < len(stores) else "error",
                            offers=offers, catalog_price_evidence=catalog_price_evidence,
                            error_code=access_failure['code'] if access_failure and not offers else None,
                            stores=stores + ambiguous, truncated=True, message=message,
                            browser_evidence={"pagination": pagination, 'branches':context_checks, 'store_map_status':map_status,
                                              'price_retry':price_retry,
                                              'failure_scope':'source' if access_failure else ('branch' if price_retry and price_retry['stop_reason'] else None),
                                              **({'read_failure':access_failure} if access_failure else {}),
                                              "catalog_scope": "saved_articles_with_store_prices" if saved_discovery is not None
                                              else "network_index_with_store_prices" if discovery is not None else "suggestions"})
