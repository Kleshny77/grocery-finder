"""Read the native Magnolia pickup catalog with a separate session per shop."""
import asyncio
import html
import json
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs,urljoin,urlsplit
import httpx
from .budget import BudgetClient
from .models import Nutrition,Offer,SourceResult,Store,now
from .normalize import clean,distance,finalize_offer,number
from .ranking import relevance

BASE='https://shop.mgnl.ru'
SELECTOR='/bitrix/js/ctweb.yandexdelivery.custom/'


def native_shops(text,req):
    marker=re.search(r'"STORES":\[\{',text)
    if not marker:raise ValueError('No official store list')
    rows=json.JSONDecoder().raw_decode(text[marker.end()-2:])[0]
    result=[]
    for row in rows:
        coords=row.get('POINT') or []
        if len(coords)!=2 or row.get('ACTIVE')!='Y':continue
        lat,lon=number(coords[0]),number(coords[1])
        if lat is None or lon is None or not row.get('ADDRESS'):continue
        metres=distance(req.location.latitude,req.location.longitude,lat,lon)
        if metres<=req.location.radius_m:result.append(Store(id=str(row['ID']),name='Магнолия',
            address=clean(row['ADDRESS']),latitude=lat,longitude=lon,distance_m=metres))
    return sorted(result,key=lambda s:s.distance_m)


def validate_context(text,store):
    m=re.search(r'<script[^>]*id="mgnl-state"[^>]*>(.*?)</script>',text,re.S)
    if not m:raise ValueError('No selected catalog state')
    state=json.loads(m[1])
    if not state.get('hasStore') or str((state.get('store') or {}).get('id'))!=store.id or state.get('pickup') is not True:
        raise ValueError('Wrong selected branch or mode')
    return state


async def select_pickup(client, store):
    # The native selector stores the anonymous pickup choice in these cookies.
    for key in ('current_store', 'mgnl_pickup_store'):
        client.cookies.set(key, store.id, domain='shop.mgnl.ru', path='/')
    response = await client.post(SELECTOR+'regionality.php', params={'action':store.id,'expires':30})
    response.raise_for_status()
    region = re.search(r"\$\.cookie\('current_region',\s*(\d+),", response.text)
    if not region:
        raise ValueError('Store-to-region selection failed')
    client.cookies.set('current_region', region[1], domain='shop.mgnl.ru', path='/')
    return region[1]


class ProductPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.buy = None
        self.price_visible = False
        self.title = []
        self.old_price = []
        self.read_title = False
        self.old_price_depth = 0
        self.buy_depth = 0
        self.images = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get('class', '').split()
        if tag == 'section':
            if 'data-m-pdp-buy' in attrs:
                self.buy = attrs
                self.buy_depth = 1
            elif self.buy_depth:
                self.buy_depth += 1
        if tag == 'h1':
            self.read_title = True
        if tag == 'img' and 'm-pgal__img' in classes and attrs.get('src') and attrs.get('alt'):
            self.images.append((attrs['alt'],urljoin(BASE,attrs['src'])))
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
    section = re.search(r'<section[^>]*class="m-pdp-facts__nutri"[^>]*>(.*?)</section>',text,re.S)
    if not section:
        return Nutrition()
    heading = re.search(r'<h2[^>]*>(.*?)</h2>',section[1],re.S)
    basis = re.search(r'на\s+100\s*(г|мл)\b',clean(heading[1]),re.I) if heading else None
    fields = {'ккал':'kcal','белки':'protein','жиры':'fat','углеводы':'carbs','клетчатка':'fiber'}
    values = {}
    if not basis:
        return Nutrition()
    pattern = r'<span class="m-nutri__value">(.*?)</span>\s*<span class="m-nutri__label">(.*?)</span>'
    for raw, label in re.findall(pattern,section[1],re.S):
        value = number(clean(raw))
        if (key:=fields.get(clean(label).casefold())) and value is not None and value>=0:
            if key in values:return Nutrition()
            values[key] = value
    return Nutrition(basis='100g' if basis[1].casefold()=='г' else '100ml',evidence=url,**values) if values else Nutrition()


def parse_selected_product(text, old, stamp):
    from .product_media import attach_photo
    validate_context(text, old.store)
    page = ProductPage()
    page.feed(text)
    buy = page.buy or {}
    if buy.get('data-m-product') != old.catalog_product_id or not page.price_visible:
        return None
    name = clean(''.join(page.title))
    basis = {'шт':'package', 'кг':'kg', 'л':'liter'}.get(buy.get('data-measure'))
    price = number(buy.get('data-price'))
    regular = number(''.join(page.old_price))
    if not name or not basis or price is None or price <= 0:
        return None
    unavailable = 'is-out' in buy.get('class', '').split() and number(buy.get('data-max')) == 0
    offer = finalize_offer(old.model_copy(update={
        'name':name, 'price_basis':basis, 'amount':None, 'amount_unit':'unknown',
        'price_rub':price, 'regular_price_rub':regular if regular and regular > price else None,
        'requires_loyalty':False, 'quantity_promotion':None, 'applied_min_quantity':None,
        'store_context_verified':True, 'stock':None, 'availability':'unavailable' if unavailable else 'unknown',
        'observed_at':stamp, 'cache_hit':False, 'metrics':{}, 'nutrition':nutrition_label(text,old.url),
    }))
    attach_photo(offer,old.catalog_product_id,name,
                 [url for title,url in page.images if clean(title)==name],stamp)
    return offer


class Cards(HTMLParser):
    def __init__(self):super().__init__();self.cards=[];self.current=None;self.title=False;self.next=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='article' and a.get('data-m-product'):self.current={**a,'name':''}
        if self.current is not None and tag=='a' and 'm-card__title' in a.get('class','').split():
            self.title=True;self.current['url']=a.get('href','')
        if tag=='link' and a.get('rel')=='next':self.next=a.get('href')
    def handle_data(self,data):
        if self.current is not None and self.title:self.current['name']+=data
    def handle_endtag(self,tag):
        if tag=='a':self.title=False
        if tag=='article' and self.current is not None:self.cards.append(self.current);self.current=None


def product_path(url):
    parts=urlsplit(urljoin(BASE,url or ''))
    if (parts.scheme=='https' and parts.netloc=='shop.mgnl.ru'
            and re.fullmatch(r'/catalog/[a-zA-Z0-9_-]+/',parts.path)):
        return parts.path
    return None


def selected_product_path(text, store, sku):
    validate_context(text,store)
    parser=Cards()
    parser.feed(text)
    paths={path for row in parser.cards if row.get('data-m-product')==sku
           if (path:=product_path(row.get('url')))}
    return paths.pop() if len(paths)==1 else None


def parse_card(row,store,stamp):
    price=number(row.get('data-price'));unit=row.get('data-measure')
    if unit not in {'шт','кг','л'} or price is None or price<=0 or not row.get('name'):return None
    # Whole-package display prices only; ratio is an order step, not a package weight.
    return finalize_offer(Offer(id=store.id+':'+row['data-m-product'],source='magnolia',sales_channel='direct',
        catalog_product_id=row['data-m-product'],name=clean(row['name']),price_rub=price,
        price_basis={'шт':'package','кг':'kg','л':'liter'}[unit],store=store,store_context_verified=True,
        fulfillment='pickup',availability='unknown',observed_at=stamp,url=urljoin(BASE,row['url']),
        evidence_urls=[BASE+'/catalog/',BASE+SELECTOR+'delivery.php',BASE+SELECTOR+'regionality.php'],
        warnings=['Прямой каталог самовывоза выбранного филиала. Кассовая цена и физический остаток не проверялись.']))


def search_page_matches(url, query, page):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != 'shop.mgnl.ru' or parts.path != '/catalog/':
        return False
    params = parse_qs(parts.query)
    positions = [values for key, values in params.items() if re.fullmatch(r'PAGEN_\d+', key)]
    return params.get('q') == [query] and (positions == [[str(page)]] or (page == 1 and not positions))


class Magnolia:
    id,name='magnolia','Магнолия'
    background_http=True
    def __init__(self,transport):self.t=transport
    def client(self):return BudgetClient(base_url=BASE,timeout=15,follow_redirects=True,headers={'User-Agent':'Mozilla/5.0'})
    async def search(self,req):
        async with self.client() as c:
            r=await c.post(SELECTOR+'delivery.php',headers={'X-Requested-With':'XMLHttpRequest'});r.raise_for_status()
            stores=native_shops(r.text,req)
        if not stores:return SourceResult(source=self.id,status='unsupported_region',message='Официальный список самовывоза Магнолии не содержит точек в заданном радиусе.')
        semaphore=asyncio.Semaphore(2)
        async def read(store):
            async with semaphore:
                try:
                    async with self.client() as c:
                        region = await select_pickup(c, store)
                        path='/catalog/';params={'q':req.query};offers={};pages=0;limited=False
                        seen, echoed_regions = set(), set()
                        duplicates = 0
                        stop_reason = None
                        while pages<4:
                            try:
                                r=await c.get(path,params=params)
                                r.raise_for_status()
                                state = validate_context(r.text, store)
                                if not search_page_matches(str(r.url), req.query, pages+1):
                                    raise ValueError('Returned search or page did not match')
                            except (httpx.HTTPError,ValueError,KeyError,TypeError):
                                if not pages:
                                    raise
                                limited, stop_reason = True, 'page_unavailable'
                                break
                            parser=Cards();parser.feed(r.text);stamp=now();pages+=1
                            page_region = state.get('regionId')
                            echoed_regions.add(str(page_region) if page_region else None)
                            ids = [row['data-m-product'] for row in parser.cards]
                            fresh_ids = set(ids) - seen
                            duplicates += len(ids) - len(fresh_ids)
                            if ids and not fresh_ids:
                                limited, stop_reason = True, 'repeated_page'
                                break
                            seen.update(ids)
                            for row in parser.cards:
                                offer=parse_card(row,store,stamp)
                                if offer and relevance(offer,req):offers[offer.id]=offer
                            limited=bool(parser.next)
                            if not parser.next or len(offers)>=req.per_source_limit:break
                            next_url=urljoin(BASE,html.unescape(parser.next))
                            if not search_page_matches(next_url, req.query, pages+1):
                                stop_reason = 'pagination_context_changed'
                                break
                            path=next_url;params=None
                        evidence = {'pages_read':pages, 'selector_region_id':region, 'region_confirmed_on_pages':echoed_regions=={region},
                                    'unique_skus_returned':len(seen), 'duplicate_sku_rows':duplicates, 'stop_reason':stop_reason}
                        return list(offers.values())[:req.per_source_limit],limited or bool(duplicates) or len(offers)>req.per_source_limit,evidence
                except (httpx.HTTPError,ValueError,KeyError,TypeError):return None
        results=await asyncio.gather(*(read(s) for s in stores));offers=[];branches=[];truncated=False
        for s,result in zip(stores,results):
            b={'store_id':s.id,'address':s.address,'distance_m':s.distance_m}
            if result is None:b.update(state='unavailable');truncated=True
            else:
                found,limited,evidence=result;offers.extend(found);truncated|=limited
                b.update(state='offers' if found else 'no_matches',offers_count=len(found),truncated=limited,**evidence)
            branches.append(b)
        checked=sum(x is not None for x in results)
        return SourceResult(source=self.id,status='partial' if checked else 'error',offers=offers,stores=stores,
            truncated=truncated,browser_evidence={'catalog_channel':'direct','scope':'selected_store_pickup','branches':branches},
            message=f'Магнолия: каталог самовывоза прочитан для {checked} из {len(stores)} филиалов в радиусе. '
                'Магазин подтверждается на каждой странице. Код региона из селектора отмечен отдельно. До четырёх страниц на филиал; КБЖУ и физические остатки неизвестны.')
