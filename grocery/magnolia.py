"""Read the native Magnolia pickup catalog with a separate session per shop."""
import asyncio
import json
from math import isfinite
import re
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs,urlencode,urljoin,urlsplit
import httpx
from .budget import BudgetClient,BudgetExceeded
from .magnolia_categories import (CATEGORY_SCOPE, PublishedCategory, category_menu_url, category_target,
                                 category_targets, published_categories, category_page_matches,
                                 validate_category_window)
from .models import Nutrition,Offer,SearchRequest,SourceResult,Store,now
from .normalize import clean,distance,finalize_offer,number
from .product_media import attach_photo, image_url
from .ranking import normalized_address, relevance

BASE='https://shop.mgnl.ru'
SELECTOR='/bitrix/js/ctweb.yandexdelivery.custom/'
CATALOG=BASE+'/catalog/'
PAGER_KEY='PAGEN_2'
ACCESS_STOPS={401:'needs_login',403:'http_forbidden',429:'rate_limited'}


def check_response(response):
    if 'Retry-After' in response.headers:
        raise httpx.HTTPStatusError('Magnolia requested a pause', request=response.request, response=response)
    response.raise_for_status()


def access_reason(error, default):
    return 'rate_limited' if 'Retry-After' in error.response.headers else ACCESS_STOPS.get(error.response.status_code, default)


def category_http_failure(error, default):
    reason = access_reason(error, default)
    code = error.response.status_code
    evidence = {'read_failure': {'code': reason, 'http_status': code}}
    if retry := error.response.headers.get('Retry-After'):
        try:
            now_seconds = time.time()
            stamp = now_seconds + int(retry) if retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
            if isfinite(stamp) and stamp > now_seconds:
                evidence['read_failure']['retry_after'] = stamp
        except (OverflowError, OSError, TypeError, ValueError):
            pass
    return reason, evidence


def category_selector(query):
    words = clean(query).split(maxsplit=1)
    return (words[1] if len(words) == 2 else '') if words and words[0].casefold() == 'категория' else None


async def read_published_category_menu(client):
    home = await client.get(BASE + '/', follow_redirects=False)
    check_response(home)
    if str(home.url) != BASE + '/':
        raise ValueError('Wrong Magnolia menu entry point')
    url = category_menu_url(home.text)
    menu = await client.get(url, follow_redirects=False)
    check_response(menu)
    if str(menu.url) != url:
        raise ValueError('Wrong Magnolia category menu')
    return published_categories(menu.text, source_url=url)


async def read_published_category(client, selector):
    return category_target(selector, await read_published_category_menu(client))


def native_shops(text,req):
    marker=re.search(r'"STORES":\[\{',text)
    if not marker:raise ValueError('No official store list')
    rows=json.JSONDecoder().raw_decode(text[marker.end()-2:])[0]
    result=[]
    for row in rows:
        if not isinstance(row,dict) or not row.get('ID'):continue
        coords=row.get('POINT') or []
        if not isinstance(coords,list) or len(coords)!=2 or row.get('ACTIVE')!='Y':continue
        lat,lon=number(coords[0]),number(coords[1])
        if lat is None or lon is None or not row.get('ADDRESS'):continue
        metres=distance(req.location.latitude,req.location.longitude,lat,lon)
        if metres<=req.location.radius_m:result.append(Store(id=str(row['ID']),name='Магнолия',
            address=clean(row['ADDRESS']),latitude=lat,longitude=lon,distance_m=metres))
    return sorted(result,key=lambda s:s.distance_m)


def validate_context(text,store,region=None):
    states=re.findall(r'<script[^>]*id="mgnl-state"[^>]*>(.*?)</script>',text,re.S)
    if len(states)!=1:raise ValueError('No unique selected catalog state')
    state=json.loads(states[0])
    selected = state.get('store') if isinstance(state,dict) else None
    if (not isinstance(selected,dict) or str(selected.get('id'))!=store.id
            or state.get('hasStore') is not True or state.get('pickup') is not True):
        raise ValueError('Wrong selected branch or mode')
    if region and state.get('regionId') not in (0, '0', None, '', region, int(region)):
        raise ValueError('Returned region differs from the selector')
    return state


async def select_pickup(client, store):
    # The native selector stores the anonymous pickup choice in these cookies.
    for key in ('current_store', 'mgnl_pickup_store'):
        client.cookies.set(key, store.id, domain='shop.mgnl.ru', path='/')
    response = await client.post(SELECTOR+'regionality.php', params={'action':store.id,'expires':30},
                                 follow_redirects=False)
    check_response(response)
    region = re.search(r"\$\.cookie\('current_region',\s*(\d+),", response.text)
    if not region:
        raise ValueError('Store-to-region selection failed')
    client.cookies.set('current_region', region[1], domain='shop.mgnl.ru', path='/')
    return region[1]


class ProductPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.buy = None
        self.buy_sections = 0
        self.price_visible = False
        self.title = []
        self.headings = 0
        self.old_price = []
        self.read_title = False
        self.old_price_depth = 0
        self.buy_depth = 0
        self.images = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get('class') or '').split()
        if tag == 'section':
            if 'data-m-pdp-buy' in attrs:
                self.buy_sections += 1
                self.buy = attrs
                self.buy_depth = 1
            elif self.buy_depth:
                self.buy_depth += 1
        if tag == 'h1':
            self.headings += 1
            self.read_title = True
        if tag == 'img' and 'm-pgal__img' in classes and attrs.get('src') and attrs.get('alt'):
            self.images.append((attrs['alt'], attrs['src']))
        if self.buy_depth and 'm-price__now' in classes:
            self.price_visible = True
        if self.buy_depth and tag == 'span':
            if self.old_price_depth or 'm-price__old' in classes:
                self.old_price_depth += 1

    def handle_data(self, data):
        if self.read_title:
            self.title.append(data)
        if self.old_price_depth:
            self.old_price.append(data)

    def handle_endtag(self, tag):
        if tag == 'section' and self.buy_depth:
            self.buy_depth -= 1
        if tag == 'h1':
            self.read_title = False
        if tag == 'span' and self.old_price_depth:
            self.old_price_depth -= 1


def nutrition_label(text, url):
    sections = re.findall(r'<section[^>]*class="m-pdp-facts__nutri"[^>]*>(.*?)</section>', text, re.S)
    if len(sections) != 1:
        return Nutrition()
    section, = sections
    heading = re.search(r'<h2[^>]*>(.*?)</h2>', section, re.S)
    basis = re.search(r'на\s+100\s*(г|мл)\b', clean(heading[1]), re.I) if heading else None
    if not basis:
        return Nutrition()
    label_basis = '100g' if basis[1].casefold() == 'г' else '100ml'
    fields = {'ккал': 'kcal', 'белки': 'protein', 'жиры': 'fat', 'углеводы': 'carbs', 'клетчатка': 'fiber'}
    pattern = r'<span class="m-nutri__value">(.*?)</span>\s*<span class="m-nutri__label">(.*?)</span>'
    values, ranges, seen = {}, {}, set()
    decimal = r'(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:[.,][0-9]+)?'
    for raw, label in re.findall(pattern, section, re.S):
        key = fields.get(clean(label).casefold())
        if key is None:
            continue
        if key in seen:
            return Nutrition()
        seen.add(key)
        unit = 'ккал' if key == 'kcal' else 'г'
        value = re.fullmatch(rf'({decimal})(?:\s*[-–—]\s*({decimal}))?(?:\s*{unit})?', clean(raw).casefold())
        if value is None:
            continue
        lower_text, upper_text = value.groups()
        lower = float(lower_text.replace(' ', '').replace(',', '.'))
        upper = float(upper_text.replace(' ', '').replace(',', '.')) if upper_text else lower
        if not (isfinite(lower) and isfinite(upper) and lower <= upper):
            continue
        if label_basis == '100g' and upper > (900 if key == 'kcal' else 100):
            continue
        if lower == upper:
            values[key] = lower
        else:
            ranges[key] = [lower, upper]
    if not values and not ranges:
        return Nutrition()
    return Nutrition(basis=label_basis, evidence=url, ranges=ranges, **values)


def matching_photo_urls(images, title):
    for alt, src in images:
        if clean(alt) != title:
            continue
        try:
            yield urljoin(BASE, src)
        except ValueError:
            continue


def _variant_name(name: str) -> str:
    return clean(name).casefold().replace('ё', 'е')


def _exact_photo_urls(images, title, *, limit):
    if not title:
        return []
    urls = dict.fromkeys(url for candidate in matching_photo_urls(images, title)
                         if (url := image_url('magnolia', candidate)))
    return list(urls)[:limit]


def _pickup_unavailable(buy):
    return 'is-out' in (buy.get('class') or '').split() and number(buy.get('data-max')) == 0


def parse_category_card_fields(text: str, store: Store, region: str | None,
                               anchor: dict[str, str], observed_at: str) -> dict | None:
    """Read exact product fields independently of a visible payable price."""
    validate_context(text, store, region)
    sku, path, measure = anchor.get('sku'), anchor.get('path'), anchor.get('measure')
    if (not isinstance(sku, str) or not sku.isdecimal() or not isinstance(path, str) or product_path(path) != path
            or measure not in ('шт', 'кг', 'л')):
        return None
    page = ProductPage()
    page.feed(text)
    page.close()
    buy = page.buy or {}
    name = clean(''.join(page.title))
    if (page.headings != 1 or page.buy_sections != 1 or not name or _variant_name(name) != _variant_name(anchor.get('name', ''))
            or buy.get('data-m-product') != sku or buy.get('data-measure') != measure):
        return None
    return {'exact_name': name, 'observed_at': observed_at,
            'nutrition': nutrition_label(text, BASE + path).model_dump(mode='json'),
            'published_availability': 'out_of_stock' if _pickup_unavailable(buy) else 'unknown',
            'photo_urls': _exact_photo_urls(page.images, name, limit=10)}


def parse_selected_product(text, old, stamp, *, region=None):
    state = validate_context(text, old.store, region)
    returned_address = state['store'].get('address')
    if returned_address and old.store.address and (not isinstance(returned_address,str)
            or normalized_address(returned_address)!=normalized_address(old.store.address)):
        raise ValueError('Returned address differs from the selected branch')
    page = ProductPage()
    page.feed(text)
    page.close()
    buy = page.buy or {}
    if page.headings!=1 or page.buy_sections!=1 or buy.get('data-m-product')!=old.catalog_product_id:
        return None
    name = clean(''.join(page.title))
    basis = {'шт':'package', 'кг':'kg', 'л':'liter'}.get(buy.get('data-measure'))
    price = number(buy.get('data-price'))
    regular = number(''.join(page.old_price))
    if not name or not basis:
        return None
    unavailable = _pickup_unavailable(buy)
    priced = page.price_visible and price is not None and isfinite(price) and price>0
    if not priced and not (unavailable and basis==old.price_basis):
        return None
    label = nutrition_label(text, old.url)
    metrics = {}
    if label.basis != 'unknown':
        metrics['nutrition_observation'] = {'scope': 'selected_store_product_detail', 'source_url': old.url,
                                            'observed_at': stamp, 'cache_hit': False}
    offer = finalize_offer(old.model_copy(update={
        'name':name, 'price_basis':basis, 'amount':None, 'amount_unit':'unknown',
        'price_rub':price if priced else old.price_rub,
        'regular_price_rub':regular if priced and regular and isfinite(regular) and regular>price else None,
        'requires_loyalty':False, 'quantity_promotion':None, 'weight_promotion':None, 'applied_min_quantity':None,
        'price_is_reference_only':not priced, 'price_audience':'public', 'price_valid_until':None, 'price_condition':None,
        'single_price_rub':None, 'single_requires_loyalty':None, 'bank_price_rub':None, 'bank_price_condition':None,
        'store_context_verified':True, 'price_context_method':'magnolia_exact_pickup_card',
        'evidence_urls':list(dict.fromkeys([old.url, *old.evidence_urls])) if old.url else old.evidence_urls,
        'stock':None, 'availability':'unavailable' if unavailable else 'unknown',
        'stock_observed_at':stamp if unavailable else None,
        'stock_evidence':'magnolia_pickup_card_unavailable' if unavailable else None,
        'observed_at':stamp if priced else old.observed_at, 'cache_hit':False, 'metrics':metrics, 'nutrition':label,
    }))
    attach_photo(offer, old.catalog_product_id, name, matching_photo_urls(page.images, name), stamp)
    return offer


class Cards(HTMLParser):
    def __init__(self):super().__init__();self.cards=[];self.current=None;self.title=False;self.next_links=[]
    @property
    def next(self):
        return self.next_links[0] if self.next_links else None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='article' and a.get('data-m-product'):self.current={**a,'name':'', 'images':[]}
        if self.current is not None:
            classes = (a.get('class') or '').split()
            if tag == 'a' and 'm-card__title' in classes:
                self.title = True
                self.current['url'] = a.get('href','')
            if tag == 'img' and 'm-card__img' in classes and a.get('alt') and a.get('src'):
                self.current['images'].append((a['alt'], a['src']))
        if (tag=='link' and a.get('rel')=='next') or (tag=='a' and a.get('aria-label')=='Следующая страница'):
            self.next_links.append(a.get('href'))
    def handle_data(self,data):
        if self.current is not None and self.title:self.current['name']+=data
    def handle_endtag(self,tag):
        if tag=='a':self.title=False
        if tag=='article' and self.current is not None:self.cards.append(self.current);self.current=None


def product_path(url):
    try:
        parts = urlsplit(urljoin(BASE,url or ''))
    except ValueError:
        return None
    if (parts.scheme=='https' and parts.netloc=='shop.mgnl.ru'
            and re.fullmatch(r'/catalog/[a-zA-Z0-9_-]+/',parts.path)):
        return parts.path
    return None


def has_saved_pickup_identity(offer):
    store = offer.store
    sku = offer.catalog_product_id or ''
    return (offer.sales_channel in {'direct','magnolia_online_pickup'} and offer.store_context_verified
            and store is not None and store.id.isascii() and store.id.isdecimal()
            and sku.isascii() and sku.isdecimal() and offer.id==store.id+':'+sku and bool(product_path(offer.url)))


def selected_product_path(text, store, sku, *, region=None):
    validate_context(text,store,region)
    parser=Cards()
    parser.feed(text)
    paths={path for row in parser.cards if row.get('data-m-product')==sku
           if (path:=product_path(row.get('url')))}
    return paths.pop() if len(paths)==1 else None


def parse_card(row,store,stamp):
    price=number(row.get('data-price'));unit=row.get('data-measure')
    if unit not in {'шт','кг','л'} or price is None or price<=0 or not row.get('name'):return None
    # Whole-package display prices only; ratio is an order step, not a package weight.
    path=product_path(row.get('url'))
    offer = finalize_offer(Offer(id=store.id+':'+row['data-m-product'],source='magnolia',sales_channel='direct',
        catalog_product_id=row['data-m-product'],name=clean(row['name']),price_rub=price,
        price_basis={'шт':'package','кг':'kg','л':'liter'}[unit],store=store,store_context_verified=True,
        fulfillment='pickup',availability='unknown',observed_at=stamp,url=BASE+path if path else None,
        evidence_urls=[BASE+'/catalog/',BASE+SELECTOR+'delivery.php',BASE+SELECTOR+'regionality.php'],
        warnings=['Прямой каталог самовывоза выбранного филиала. Кассовая цена и физический остаток не проверялись.']))
    if path:
        attach_photo(offer, offer.catalog_product_id, offer.name,
                     matching_photo_urls(row.get('images', ()), offer.name), stamp)
    return offer


def search_page_matches(url, query, page):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != 'shop.mgnl.ru' or parts.path != '/catalog/' or parts.fragment:
        return False
    params = parse_qs(parts.query, keep_blank_values=True)
    return (set(params) <= {'q', PAGER_KEY} and params.get('q') == [query]
            and params.get(PAGER_KEY, ['1']) == [str(page)])


def published_last_page(text):
    pager = re.search(r'<nav\b[^>]*class="m-pager"[^>]*>(.*?)</nav>',text,re.S)
    if not pager:
        return False
    disabled = re.findall(r'<span class="m-pager__item is-disabled"[^>]*>(.*?)</span>',pager[1],re.S)
    return any('#chevron-right"' in item for item in disabled)


@dataclass
class CatalogPage:
    number: int
    url: str
    following: str | None
    ids: list[str]
    prices: list[Offer]
    observed_at: str
    region_confirmed: bool
    stop: str | None = None
    category_variants: list[list[str | None]] = field(default_factory=list)
    declared_total: int | None = None
    native_category_id: int | None = None
    category_photo_urls: dict[str, list[str]] = field(default_factory=dict)

    def category_count_matches(self, previous_count):
        if self.declared_total is None:
            return True
        observed = previous_count + len(self.ids)
        return observed < self.declared_total if self.following else observed == self.declared_total

    def cursor(self, store, query, region, *, category=None):
        result = {'source':'magnolia','store':store.model_dump(),'sales_channel':'direct','scope':'search_results',
                  'query':query,'selector_region_id':region, 'page':self.number,
                  'next_page':self.number+1 if self.following else None,
                  'page_url':self.url,'next_url':self.following,'product_ids':self.ids,
                  'unresolved_product_ids':sorted(set(self.ids) - {o.catalog_product_id for o in self.prices}),
                  'region_confirmed_on_pages':self.region_confirmed}
        if category is not None:
            result.update(scope=CATEGORY_SCOPE, magnolia_category=category,
                          magnolia_category_boundary=self.category_variants,
                          magnolia_native_category_id=self.native_category_id,
                          total_index_hits=self.declared_total,
                          magnolia_category_photo_urls=self.category_photo_urls)
        return result


async def read_catalog_page(client, store, query, region, page, url, *, category=None):
    matches = category_page_matches if category else search_page_matches
    expected = category['path'] if category else query
    if not matches(url, expected, page):
        raise ValueError('Wrong Magnolia cursor')
    response = await client.get(url, follow_redirects=False)
    check_response(response)
    if not matches(str(response.url), expected, page):
        raise ValueError('Returned Magnolia page did not match')
    state = validate_context(response.text, store, region)
    parser = Cards()
    parser.feed(response.text)
    ids = [row['data-m-product'] for row in parser.cards]
    stamp = now()
    if category:
        try:
            window = validate_category_window(response.text, url=str(response.url), path=expected,
                                              title=category['title'], page=page)
        except ValueError as error:
            reason = str(error).removeprefix('category_')
            if reason not in {'pagination_unverified', 'pagination_context_changed'}:
                reason = 'context_unverified'
            return CatalogPage(page, str(response.url), None, [], [], stamp, False, reason)
        if any(not re.fullmatch(r'[0-9]+', ident) for ident in ids) or not ids and (page > 1 or window['next_url']):
            return CatalogPage(page, str(response.url), None, [], [], stamp, False, 'pagination_unverified')
        variants = [[row['data-m-product'], clean(row.get('name')), product_path(row.get('url')),
                     row.get('data-measure')] for row in parser.cards]
        photo_urls = {row['data-m-product']: photos for row in parser.cards
                      if (photos := _exact_photo_urls(row.get('images', ()), clean(row.get('name')), limit=3))}
        prices = [offer for row in parser.cards if (offer := parse_card(row, store, stamp))]
        for offer in prices:
            offer.price_context_method = 'magnolia_published_category_pickup'
            offer.evidence_urls.insert(0, str(response.url))
            offer.metrics['catalog_read'] = {'scope':'published_category', 'category_path':expected,
                                             'match_query':clean(query).casefold().replace('ё','е')}
        return CatalogPage(page, str(response.url), window['next_url'], ids, prices, stamp,
                           str(state.get('regionId')) == region, category_variants=variants,
                           declared_total=window.get('declared_total'), native_category_id=window.get('native_category_id'),
                           category_photo_urls=photo_urls)
    prices = [offer for row in parser.cards if (offer := parse_card(row, store, stamp))]
    links = {urljoin(BASE,link) if link else '' for link in parser.next_links}
    terminal = published_last_page(response.text)
    following = next(iter(links)) if len(links) == 1 else None
    stop = None
    if links and (len(links) != 1 or not search_page_matches(following, query, page+1) or terminal):
        stop, following = 'pagination_context_changed', None
    elif not following and not terminal:
        stop = 'pagination_unverified'
    if not ids and (page > 1 or following):
        stop, following = 'pagination_unverified', None
    return CatalogPage(page, str(response.url), following, ids, prices, stamp,
                       str(state.get('regionId')) == region, stop)


def search_start_url(query):
    return CATALOG+'?'+urlencode({'q':query})


async def read_directory(client, req):
    response = await client.post(SELECTOR+'delivery.php', headers={'X-Requested-With':'XMLHttpRequest'},
                                 follow_redirects=False)
    check_response(response)
    return native_shops(response.text,req)


class Magnolia:
    id,name='magnolia','Магнолия'
    background_http=True
    def __init__(self,transport,*,continuation_client=None):
        self.t=transport
        self.continuation_client=continuation_client
        self.continuation_state=None
        self.verify_boundary=True
        self.pickup=None
        self.category=None
        self.category_menu=None

    def client(self):return BudgetClient(base_url=BASE,timeout=15,follow_redirects=True,headers={'User-Agent':'Mozilla/5.0'})

    async def plan_categories(self, request: SearchRequest, store_id: str,
                              selectors: list[str] | None) -> tuple[Store, tuple[PublishedCategory, ...], dict[str, str]]:
        async with self.client() as client:
            matches = [store for store in await read_directory(client, request) if store.id == store_id]
            if len(matches) != 1:
                raise ValueError('context_unverified')
            store, = matches
            menu = await read_published_category_menu(client)
        return store, category_targets(selectors, menu), menu

    def failure(self, reason, *, evidence=None):
        return SourceResult(source=self.id,status='partial',error_code=reason,truncated=True,browser_evidence=evidence or {})

    def changed(self, store):
        return SourceResult(source=self.id,status='partial',error_code='page_changed',stores=[store],
                            browser_evidence={'pagination_restart_store_id':store.id})

    async def read_catalog(self, req):
        from .continuation import same_branch

        client = self.continuation_client
        state = self.continuation_state
        expected = Store.model_validate(state['store'])
        following = state['next_page']
        category = state.get('magnolia_category')
        try:
            if self.pickup is not None and not same_branch(self.pickup[0], expected):
                return self.failure('context_unverified')
            if category is not None:
                if self.category_menu is None:
                    self.category_menu = await read_published_category_menu(client)
                current = category_target(category['path'],self.category_menu)
                if current != category:
                    return self.failure('category_context_changed')
                self.category = current
            if self.pickup is None:
                matches = [s for s in await read_directory(client, req) if same_branch(s, expected)]
                if len(matches) != 1:
                    return self.failure('context_unverified')
                store, = matches
                self.pickup = store, await select_pickup(client, store)
            store, region = self.pickup
            if not same_branch(store, expected):
                return self.failure('context_unverified')
            if following > 1 and region != state['selector_region_id']:
                return self.changed(store)
            if following > 1 and self.verify_boundary:
                boundary = await read_catalog_page(client, store, req.query, region, state['page'], state['page_url'],
                                                   category=category)
                if boundary.stop:
                    return self.failure(boundary.stop)
                if (boundary.ids != state['product_ids'] or boundary.following != state['next_url']
                        or category and (boundary.category_variants != state.get('magnolia_category_boundary')
                                         or boundary.declared_total != state.get('total_index_hits')
                                         or boundary.native_category_id != state.get('magnolia_native_category_id'))):
                    return self.changed(store)
            start = BASE + category['path'] if category else search_start_url(req.query)
            url = start if following == 1 else state['next_url']
            page = await read_catalog_page(client, store, req.query, region, following, url, category=category)
        except BudgetExceeded:
            return self.failure('request_budget')
        except httpx.HTTPStatusError as error:
            if category:
                reason, evidence = category_http_failure(error, 'page_unavailable')
                return self.failure(reason, evidence=evidence)
            return self.failure(access_reason(error, 'page_unavailable'))
        except (httpx.HTTPError,ValueError,KeyError,TypeError):
            return self.failure('context_unverified')
        if page.stop:
            return self.failure(page.stop)
        seen = set(state.get('seen_ids', ()))
        if len(set(page.ids)) != len(page.ids) or set(page.ids) & seen:
            return self.failure('overlapping_pages')
        if category:
            if following > 1 and (page.declared_total != state.get('total_index_hits')
                                  or page.native_category_id != state.get('magnolia_native_category_id')):
                return self.changed(store)
            if not page.category_count_matches(len(seen)):
                return self.failure('category_count_mismatch')
        cursor = page.cursor(store,req.query,region,category=category)
        cursor['region_confirmed_on_pages'] &= following == 1 or state['region_confirmed_on_pages']
        offers = [o for o in page.prices if relevance(o,req)]
        branch = {'store_id':store.id,'address':store.address,'distance_m':store.distance_m,
                  'state':'offers' if offers else 'prices_unverified' if page.ids and not page.prices else 'no_matches',
                  'observed_at':page.observed_at,'selector_region_id':region,
                  'region_confirmed_on_pages':cursor['region_confirmed_on_pages']}
        return SourceResult(source=self.id,status='partial',offers=offers,stores=[store],
                            truncated=page.following is not None,catalog_price_evidence=page.prices,
                            browser_evidence={'catalog_channel':'direct','scope':'selected_store_pickup',
                                              'branches':[branch],'pagination':[cursor]})

    async def read_branch(self, req, store, *, category=None):
        branch = {'store_id':store.id,'address':store.address,'distance_m':store.distance_m,'state':'unavailable'}
        prices, offers, seen, pages, checkpoint = [], [], set(), [], None
        attempts, duplicates, reason = 0, 0, None
        url = BASE + category['path'] if category else search_start_url(req.query)
        async with self.client() as client:
            try:
                region = await select_pickup(client, store)
                branch['selector_region_id'] = region
                for number in range(1, 2 if category else 5):
                    page = await read_catalog_page(client, store, req.query, region, number, url, category=category)
                    attempts += 1
                    if category and (page.stop or not page.category_count_matches(len(seen))):
                        reason = page.stop or 'category_count_mismatch'
                        break
                    duplicates = len(page.ids) - len(set(page.ids) - seen)
                    if duplicates:
                        reason = 'repeated_page' if set(page.ids) <= seen else 'overlapping_pages'
                        break
                    seen.update(page.ids)
                    pages.append(page)
                    prices.extend(page.prices)
                    offers.extend(offer for offer in page.prices if relevance(offer, req))
                    if page.stop:
                        reason = page.stop
                        break
                    checkpoint = page.cursor(store,req.query,region,category=category)
                    checkpoint.update(initial_processed_ids=sorted(seen), pages_read=len(pages),
                        unresolved_product_ids=sorted(seen - {o.catalog_product_id for o in prices}),
                        region_confirmed_on_pages=all(p.region_confirmed for p in pages))
                    if page.following is None or len(offers) >= req.per_source_limit:
                        break
                    url = page.following
            except BudgetExceeded:
                reason = 'request_budget'
            except httpx.HTTPStatusError as error:
                reason = access_reason(error, 'page_unavailable')
            except (httpx.HTTPError,ValueError,KeyError,TypeError):
                reason = 'context_unverified'
        truncated = bool(reason or (checkpoint and checkpoint['next_page']) or len(offers)>req.per_source_limit)
        if pages and (seen or not reason):
            branch.update(state='offers' if offers else 'prices_unverified' if seen and not prices else 'no_matches',
                          observed_at=pages[-1].observed_at,
                          region_confirmed_on_pages=all(p.region_confirmed for p in pages))
        branch.update(pages_read=attempts, verified_pages=checkpoint['pages_read'] if checkpoint else 0,
                      unique_skus_returned=len(seen), duplicate_sku_rows=duplicates, stop_reason=reason,
                      truncated=truncated, offers_count=min(len(offers),req.per_source_limit))
        if checkpoint and reason and reason != 'request_budget':
            checkpoint['stop_reason'] = reason
        return branch, offers[:req.per_source_limit], prices, checkpoint

    async def search(self,req):
        selector = category_selector(req.query)
        category = None
        try:
            async with self.client() as client:
                stores=await read_directory(client, req)
                if stores and selector is not None:
                    category = await read_published_category(client, selector)
        except BudgetExceeded:
            return self.failure('request_budget')
        except httpx.HTTPStatusError as error:
            if selector is not None:
                reason, evidence = category_http_failure(error, 'catalog_unavailable')
                return self.failure(reason, evidence=evidence)
            return self.failure(access_reason(error, 'directory_unavailable'))
        except (httpx.HTTPError,ValueError,TypeError) as error:
            if selector is not None:
                reason = str(error)
                return self.failure(reason if re.fullmatch(r'category_[a-z_]+', reason) else 'category_context_unverified')
            return self.failure('directory_unavailable')
        if not stores:
            return SourceResult(source=self.id,status='unsupported_region',
                message='Официальный список самовывоза Магнолии не содержит точек в заданном радиусе.')
        if category is not None:
            results = []
            for store in stores:
                result = await self.read_branch(req, store, category=category)
                results.append(result)
                if result[0]['stop_reason'] in {'needs_login', 'http_forbidden', 'rate_limited', 'request_budget'}:
                    break
        else:
            semaphore=asyncio.Semaphore(2)
            async def read(store):
                async with semaphore:
                    return await self.read_branch(req,store)
            results=await asyncio.gather(*(read(s) for s in stores))
        branches=[row[0] for row in results]
        checked=sum(branch['state']!='unavailable' for branch in branches)
        scope = {'catalog_channel':'direct','scope':'selected_store_pickup', 'branches':branches,
                 'pagination':[cursor for _,_,_,cursor in results if cursor is not None]}
        if category is not None:
            scope.update(scope=CATEGORY_SCOPE, published_category=category)
        return SourceResult(source=self.id,status='partial' if checked else 'error',stores=stores,
            offers=[offer for _,offers,_,_ in results for offer in offers],
            catalog_price_evidence=[offer for _,_,prices,_ in results for offer in prices],
            truncated=any(branch['truncated'] for branch in branches),
            error_code=next((branch['stop_reason'] for branch in branches if branch['stop_reason']), None) if not checked else None,
            browser_evidence=scope,
            message=f'Магнолия: каталог самовывоза прочитан для {checked} из {len(stores)} филиалов в радиусе. '
                'Магазин подтверждается на каждой странице. Код региона из селектора отмечен отдельно. '
                + ('Проверена первая страница опубликованной категории. Сохранены цены и состояние чтения.' if category else
                   'До четырёх страниц на филиал; КБЖУ и физические остатки неизвестны.'))
