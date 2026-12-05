"""Branch-scoped Bristol catalogs; hidden/range prices never become offers."""
import asyncio
import hashlib
import json
import math
import re
import time

from .background_worker import (BackgroundCatalogWorker, CatalogAccessBlocked, CatalogFormatError,
                                CatalogHTTPError, response_http_status)
from .budget import BudgetExceeded, current_budget
from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, assorted_product, clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance
from .product_media import attach_photo, image_url
from .transport import NetworkBlocked


PAGE_SIZE = 24
SEARCH_PAGE_LIMIT = 5
RANGE_PRICE_TYPES = {'one_price_yellow_to', 'one_price_white_to'}
CATEGORY_SCOPE = 'published_product_category'
FOOD_CATEGORY_IDS = frozenset(range(129, 139))
CHILDREN_CATEGORY_ID = 364
CHILDREN_CATEGORY_TITLE = 'Для детей'
CHILD_FOOD_CATEGORIES = {367: 'Детское питание', 477: 'Кондитерские изделия'}
TOY_SUBCATEGORY_ID = '368'


class BristolReadError(NetworkBlocked):
    def __init__(self, code, *, details=None):
        super().__init__(code)
        self.code = code
        self.details = details


def read_failure_details(error, stage, page=None):
    if isinstance(error, BristolReadError) and isinstance(error.details, dict):
        return dict(error.details)
    code = ('request_budget' if isinstance(error, BudgetExceeded) else
            error.code if isinstance(error, (BristolReadError, CatalogAccessBlocked)) else
            'schema_changed' if isinstance(error, CatalogFormatError) else
            'timeout' if isinstance(error, asyncio.TimeoutError) else 'catalog_read_failed')
    details = {'stage':stage, 'code':code}
    if type(page) is int and page > 0:
        details['page'] = page
    if isinstance(error, CatalogHTTPError):
        status = response_http_status(error.http_status)
        if status is not None:
            details['http_status'] = status
    return details


def category_selector(query):
    words = clean(query).casefold().split(maxsplit=1)
    if not words or words[0] != 'категория':
        return None
    if len(words) != 2 or not words[1]:
        raise BristolReadError('category_context_unverified')
    return words[1]


def food_menu_fingerprint(categories, retailer_menu_rows):
    payload = json.dumps([retailer_menu_rows, categories], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def read_food_menu(rows):
    food = []
    for row in rows:
        ident = row.get('id')
        if type(ident) is not int or ident not in FOOD_CATEGORY_IDS:
            continue
        title, slug = clean(row.get('name')), row.get('slug')
        if not title or not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', slug):
            raise BristolReadError('category_context_unverified')
        food.append({'id':ident,'title':title,'slug':slug})
    parents = [row for row in rows if type(row.get('id')) is int and row['id'] == CHILDREN_CATEGORY_ID]
    if len(parents) > 1:
        raise BristolReadError('category_context_unverified')
    if parents:
        parent = parents[0]
        slug = parent.get('slug')
        if (clean(parent.get('name')) == CHILDREN_CATEGORY_TITLE and isinstance(slug, str)
                and re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', slug)):
            food.extend({'id':ident,'title':title,'slug':slug,
                         'parent_id':CHILDREN_CATEGORY_ID,'parent_title':CHILDREN_CATEGORY_TITLE}
                        for ident,title in CHILD_FOOD_CATEGORIES.items())
    if len({item['id'] for item in food}) != len(food):
        raise BristolReadError('category_context_unverified')
    food.sort(key=lambda item:item['id'])
    return {'categories':food, 'retailer_menu_rows':len(rows), 'observed_at':now(),
            'fingerprint':food_menu_fingerprint(food, len(rows))}


def numeric_price(raw):
    if isinstance(raw,str) and not re.fullmatch(r'\d+(?:[.,]\d+)?',raw.strip()):
        return None
    price = number(raw) if isinstance(raw,(str,int,float)) else None
    return price if price and math.isfinite(price) and price>0 else None


def exact_price(product):
    prices = product.get('prices') or {}
    if not isinstance(prices, dict):
        return None
    kind = prices.get('type')
    if kind is not None and not isinstance(kind,str):
        return None
    # "ВАУ" / "до ..." is not a disclosed fixed shelf price.
    if kind in RANGE_PRICE_TYPES:
        return None
    regular = numeric_price(prices.get('regular_price'))
    promo = numeric_price(prices.get('promo_price'))
    if kind in {'promo_one_price_yellow', 'two_prices_yellow'} and promo:
        return promo
    return regular


def native_product_photo(product, sku, name):
    """The native DTO binds main_photo to its SKU; the image GUID is not a product id."""
    if (not isinstance(product,dict) or not isinstance(sku,str) or not re.fullmatch(r'[1-9][0-9]{0,15}',sku)
            or type(product.get('id')) not in (str,int) or str(product['id']) != sku
            or not isinstance(product.get('name'),str) or not isinstance(name,str)
            or clean(product['name']) != clean(name) or assorted_product(name)
            or amount_from_name(name)[0] is None):
        return None
    return image_url('bristol',product.get('main_photo'))


def product_offer(product, store, shop_id, endpoint='products/search'):
    price = exact_price(product)
    name = clean(product.get('name'))
    if price is None or product.get('sale_permission') is False or product.get('id') is None or not name:
        return None
    offer = finalize_offer(Offer(id=str(product['id']), catalog_product_id=str(product['id']), source='bristol',
        name=name, price_rub=price,
        regular_price_rub=numeric_price((product.get('prices') or {}).get('regular_price')),
        url='https://bristol.ru/product/' + str(product['id']), store=store,
        store_context_verified=True, fulfillment='pickup', observed_at=now(), availability='unknown', stock=None,
        evidence_urls=['https://api.mobile.bristol.ru/api/v2/shops/' + str(shop_id),
            'https://api.mobile.bristol.ru/api/v3/' + endpoint + '?shop_number=' + store.id],
        warnings=['Цена опубликована для выбранного филиала. КБЖУ и точный физический остаток неизвестны.']))
    if photo := native_product_photo(product,offer.catalog_product_id,offer.name):
        attach_photo(offer,offer.catalog_product_id,offer.name,[photo],offer.observed_at)
    return offer


def listing_name(product):
    name = product.get('name')
    return clean(name) if isinstance(name, str) else ''


def listing_variants_fingerprint(rows):
    variants = [(str(row['id']), listing_name(row)) for row in rows]
    return hashlib.sha256(json.dumps(variants, ensure_ascii=False).encode()).hexdigest()


def category_listing_card(product, observed_at):
    name = listing_name(product)
    if not name:
        return None
    card = {'name':name, 'observed_at':observed_at, 'published_availability':'unknown'}
    amount, unit = amount_from_name(name)
    if amount is not None and math.isfinite(amount) and not assorted_product(name):
        card.update(package_amount=amount, package_unit=unit)
        if photo := native_product_photo(product,str(product.get('id')),name):
            card['photo_candidate'] = photo
    segments = product.get('remnants_amount')
    # The retailer displays this value as a five-segment indicator.
    if type(segments) is int and 0 <= segments <= 5:
        card['published_stock_indicator_segments'] = segments
    return card


class Bristol(BackgroundCatalogWorker):
    id, name, worker_name = 'bristol', 'Бристоль', 'bristol'

    def __init__(self, transport):
        super().__init__(transport)
        self.continuation_state = None
        self.verify_boundary = False
        self.continuation_branch = None

    def startup_failure_evidence(self, evidence, code, status=None):
        failure = {'stage':'startup','code':code}
        if phase := evidence.get('failure_stage'):
            failure['phase'] = phase
        if status := response_http_status(status):
            failure['http_status'] = status
        return {**evidence,'read_failure':failure}

    async def api(self, path, **params):
        return await self.read({'path':path, 'params':params})

    async def nearby(self, req):
        lat, lon, radius = req.location.latitude, req.location.longitude, req.location.radius_m
        dy = radius / 111000
        dx = dy / math.cos(math.radians(lat))
        mapped = await self.api('/api/v3/shops/by_square', **{
            'bottom_left[lat]':lat-dy, 'bottom_left[lon]':lon-dx,
            'top_right[lat]':lat+dy, 'top_right[lon]':lon+dx, 'limit':20})
        rows = mapped.get('shops')
        if not isinstance(rows,list) or not all(isinstance(row,dict) for row in rows):
            raise CatalogFormatError('Официальная карта «Бристоля» не вернула список.')
        selected = []
        for raw in rows:
            slat, slon = number(raw.get('lat')), number(raw.get('lon'))
            if slat is None or slon is None or raw.get('store_status') != 'opened':
                continue
            meters = distance(lat, lon, slat, slon)
            if meters > radius or not raw.get('id') or not raw.get('number') or not raw.get('name'):
                continue
            store = Store(id=str(raw['number']), name=self.name, address=clean(raw['name']),
                latitude=slat, longitude=slon, distance_m=meters)
            selected.append((store, raw))
        return sorted(selected, key=lambda pair: (pair[0].distance_m, pair[0].id))

    async def verify_shop(self, store, raw):
        card = await self.api('/api/v2/shops/' + str(raw['id']))
        shop = card.get('shop')
        if not isinstance(shop,dict) or str(shop.get('number')) != store.id:
            raise BristolReadError('store_context_unverified')
        for field in ('id','community_id','store_status'):
            if field in shop and str(shop[field]) != str(raw.get(field)):
                raise BristolReadError('store_context_unverified')
        if 'name' in shop and normalized_address(shop['name']) != normalized_address(store.address):
            raise BristolReadError('store_context_unverified')
        if 'lat' in shop or 'lon' in shop:
            lat, lon = number(shop.get('lat')), number(shop.get('lon'))
            if lat is None or lon is None or distance(lat,lon,store.latitude,store.longitude) > 30:
                raise BristolReadError('store_context_unverified')

    async def verified_saved_branch(self, req, state):
        expected = Store.model_validate(state['store'])
        if self.continuation_branch is None:
            candidates = [(store,raw) for store,raw in await self.nearby(req) if store.id==expected.id]
            if len(candidates)!=1:
                raise BristolReadError('store_context_unverified')
            store, raw = candidates[0]
            if (str(raw['id']) != str(state['shop_id']) or raw.get('community_id') != state.get('community_id')
                    or normalized_address(store.address) != normalized_address(expected.address)
                    or distance(store.latitude,store.longitude,expected.latitude,expected.longitude)>30):
                raise BristolReadError('store_context_unverified')
            await self.verify_shop(store,raw)
            self.continuation_branch = store, raw
        return self.continuation_branch

    async def search_page(self, req, store, raw, page):
        data = await self.api('/api/v3/products/search', shop_number=store.id,
            community_id=raw.get('community_id'), query=req.query, page=page,
            count=PAGE_SIZE, products_without_shop=False)
        rows = data.get('promo_products')
        if not isinstance(rows,list) or len(rows)>PAGE_SIZE or not all(isinstance(row,dict) for row in rows):
            raise BristolReadError('schema_changed')
        if any('shop_number' in item and str(item['shop_number']) != store.id for item in (data,*rows)):
            raise BristolReadError('store_context_unverified')
        ids = [value for row in rows if (value:=str(row.get('id'))).isascii() and value.isdecimal()]
        if len(ids)!=len(rows) or len(set(ids))!=len(ids):
            raise BristolReadError('overlapping_page')
        total = data.get('products_count')
        if isinstance(total,str) and total.isascii() and total.isdecimal():
            total = int(total)
        if total is not None and (type(total) is not int or total<0):
            raise BristolReadError('schema_changed')
        return rows, ids, total

    async def selected_category(self, selector, store, state=None):
        data = await self.api('/api/v2/regular/catalog/categories', consumer='website', shop_number=store.id)
        rows = data.get('regular_categories') if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise BristolReadError('category_context_unverified')
        menu = read_food_menu(rows)
        matches = [row for row in menu['categories'] if selector in (str(row['id']),
            (row['parent_title'] + ' / ' + row['title']).casefold() if row.get('parent_id') else row['title'].casefold())]
        if len(matches) != 1:
            raise BristolReadError('category_context_unverified')
        row = matches[0]
        selected = dict(bristol_category_id=row['id'], bristol_category_title=row['title'], bristol_category_slug=row['slug'])
        parent_keys = ('bristol_category_parent_id','bristol_category_parent_title')
        if row.get('parent_id'):
            selected.update(bristol_category_parent_id=row['parent_id'], bristol_category_parent_title=row['parent_title'])
        if state and (state.get('scope') != CATEGORY_SCOPE
                      or any(state.get(key) != value for key, value in selected.items())
                      or not row.get('parent_id') and any(key in state for key in parent_keys)):
            raise BristolReadError('category_context_unverified')
        return selected, menu

    async def category_page(self, store, raw, page, category, *, allow_empty_tail=False):
        ident, title = category['bristol_category_id'], category['bristol_category_title']
        parent = category.get('bristol_category_parent_id')
        native_id, native_title = ident, title
        params = dict(shop_number=store.id, community_id=raw.get('community_id'), page=page, count=PAGE_SIZE)
        if parent is not None:
            if (type(parent) is not int or parent != CHILDREN_CATEGORY_ID or ident not in CHILD_FOOD_CATEGORIES
                    or title != CHILD_FOOD_CATEGORIES[ident]
                    or category.get('bristol_category_parent_title') != CHILDREN_CATEGORY_TITLE):
                raise BristolReadError('category_context_unverified')
            native_id, native_title = parent, CHILDREN_CATEGORY_TITLE
            params.update(category_id=parent, subcategory_list=ident)
        else:
            params.update(category_id=ident, products_without_shop=False)
        data = await self.api('/api/v3/products', **params)
        if not isinstance(data, dict):
            raise BristolReadError('category_context_unverified')
        rows, breadcrumbs, filters = data.get('promo_products'), data.get('breadcrumbs'), data.get('filters')
        if parent is not None and allow_empty_tail and page > 1 and rows == [] and filters is None:
            filters = []
        if (data.get('category_name') != native_title or not isinstance(breadcrumbs, list) or not breadcrumbs
                or not isinstance(breadcrumbs[-1], dict)
                or breadcrumbs[-1].get('url') != '/category/' + str(native_id)
                or clean(breadcrumbs[-1].get('name')) != native_title
                or not isinstance(filters, list) or not all(isinstance(item, dict) for item in filters)):
            raise BristolReadError('category_context_unverified')
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE or not all(isinstance(row, dict) for row in rows):
            raise BristolReadError('schema_changed')
        if any('shop_number' in item and str(item['shop_number']) != store.id for item in (data, *rows)):
            raise BristolReadError('store_context_unverified')
        children = [item for item in filters if item.get('filter_by') == 'subcategory_list']
        allowed = {str(ident)}
        if len(children) > 1:
            raise BristolReadError('category_context_unverified')
        if children:
            items = children[0].get('items')
            if (not isinstance(items, list) or not all(isinstance(item, dict)
                    and type(item.get('id')) is int and item['id'] > 0 and clean(item.get('name')) for item in items)
                    or len({item['id'] for item in items}) != len(items)):
                raise BristolReadError('category_context_unverified')
            if parent is not None:
                selected_children = [item for item in items if item['id'] == ident]
                if len(selected_children) != 1 or clean(selected_children[0]['name']) != title:
                    raise BristolReadError('category_context_unverified')
            else:
                allowed.update(str(item['id']) for item in items)
        elif parent is not None and not (allow_empty_tail and page > 1 and not rows):
            raise BristolReadError('category_context_unverified')
        for row in rows:
            membership = row.get('categories')
            if (not isinstance(membership, list) or not all(type(value) in (str, int)
                    and str(value).isascii() and str(value).isdecimal() for value in membership)):
                raise BristolReadError('category_context_unverified')
            tags = {str(value) for value in membership}
            if not allowed.intersection(tags) or (parent is not None and TOY_SUBCATEGORY_ID in tags):
                raise BristolReadError('category_context_unverified')
        ids = [str(row['id']) for row in rows if type(row.get('id')) in (str, int)
               and str(row['id']).isascii() and str(row['id']).isdecimal()]
        if len(ids) != len(rows) or len(set(ids)) != len(ids):
            raise BristolReadError('overlapping_page')
        total = data.get('products_count')
        if isinstance(total, str) and total.isascii() and total.isdecimal():
            total = int(total)
        if total is not None and (type(total) is not int or total < 0):
            raise BristolReadError('schema_changed')
        return rows, ids, total

    async def read_branch(self, req, store, raw, state=None, category=None):
        offset = state['next_offset'] if state else 0
        total = state.get('total_index_hits') if state else None
        previous = state.get('boundary_ids',[]) if state else []
        seen, ordered, visible, priced, gaps = set(previous), [], [], [], {}
        ending, pages, stop = False, 0, None
        read_failure, stage, attempted_page = None, 'cursor_context', None
        head = state.get('bristol_category_head') if state and offset else None
        head_variants = state.get('bristol_category_head_variants') if state and offset else None
        boundary_variants = state.get('bristol_category_boundary_variants') if state and offset else None
        category_cards = {}
        head_verified = False
        if category and state:
            seen.update(state.get('seen_ids', []))
        first_page = offset//PAGE_SIZE + 1
        page_limit = 1 if state else SEARCH_PAGE_LIMIT

        async def read_page(page):
            if category:
                return await self.category_page(store, raw, page, category,
                    allow_empty_tail=bool(category.get('bristol_category_parent_id') and head and page > 1))
            return await self.search_page(req, store, raw, page)

        try:
            if category and offset and (not isinstance(head, list) or not head
                    or not all(isinstance(sku, str) and sku.isascii() and sku.isdecimal() for sku in head)
                    or len(head) > PAGE_SIZE or len(set(head)) != len(head)):
                raise BristolReadError('category_context_unverified')
            if offset%PAGE_SIZE:
                raise BristolReadError('pagination_gap')
            if offset and self.verify_boundary:
                stage, attempted_page = 'boundary', first_page-1
                repeated, ids, reported = await read_page(first_page-1)
                if (ids != previous or reported != total or category and boundary_variants is not None
                        and listing_variants_fingerprint(repeated) != boundary_variants):
                    raise BristolReadError('page_changed')
            for page in range(first_page,first_page+page_limit):
                stage, attempted_page = 'page', page
                budget = current_budget.get()
                if category and budget and budget.remaining() < 2:
                    raise BudgetExceeded('Нужен лимит на страницу и итоговую сверку филиала')
                rows, ids, reported = await read_page(page)
                observed_at = now() if category else None
                if (offset or pages) and total!=reported:
                    raise BristolReadError('page_changed' if state else 'changed_total')
                total = reported
                if seen.intersection(ids):
                    raise BristolReadError('overlapping_page')
                after = offset+len(ordered)+len(ids)
                if total is not None and (after>total or (len(ids)<PAGE_SIZE and after<total)):
                    raise BristolReadError('short_page')
                candidate_ending = after == total if total is not None else len(ids) < PAGE_SIZE
                if category:
                    variants = listing_variants_fingerprint(rows)
                    if head is None:
                        head, head_variants = list(ids), variants
                    if candidate_ending:
                        stage, attempted_page = 'head', 1
                        if budget and budget.remaining() < 2:
                            raise BudgetExceeded('Нужен лимит на начало категории и итоговую сверку филиала')
                        repeated, repeated_head, head_total = await read_page(1)
                        repeated_variants = listing_variants_fingerprint(repeated)
                        if (repeated_head != head or head_total != total
                                or head_variants is not None and repeated_variants != head_variants):
                            raise BristolReadError('page_changed')
                        head_variants = repeated_variants
                        head_verified = True
                    boundary_variants = variants
                stage, attempted_page = 'page', page
                for sku, product in zip(ids,rows):
                    if category and (card := category_listing_card(product, observed_at)):
                        category_cards[sku] = card
                    offer = product_offer(product,store,raw['id'],'products' if category else 'products/search')
                    if offer:
                        if category:
                            category_id = category['bristol_category_id']
                            parent_id = category.get('bristol_category_parent_id')
                            offer.metrics['catalog_read'] = dict(scope='published_category', category_id=category_id,
                                category_title=category['bristol_category_title'], category_slug=category['bristol_category_slug'],
                                match_query=req.query.lower().replace('ё', 'е').strip())
                            offer.evidence_urls[-1] += f'&category_id={parent_id or category_id}'
                            if parent_id is not None:
                                offer.metrics['catalog_read']['parent_category_id'] = parent_id
                                offer.evidence_urls[-1] += f'&subcategory_list={category_id}'
                        priced.append(offer)
                        if relevance(offer,req) and len(visible)<req.per_source_limit:
                            visible.append(offer)
                    else:
                        fields = product.get('prices')
                        if product.get('sale_permission') is False:
                            gaps[sku] = 'sale_not_published'
                        elif isinstance(fields,dict) and str(fields.get('type')) in RANGE_PRICE_TYPES:
                            gaps[sku] = 'price_range_only'
                        else:
                            gaps[sku] = 'numeric_price_missing' if clean(product.get('name')) else 'variant_not_verified'
                seen.update(ids)
                ordered.extend(ids)
                previous = ids
                pages += 1
                ending = candidate_ending
                if ending or len(visible)>=req.per_source_limit:
                    break
        except BudgetExceeded as error:
            stop = 'request_budget'
            read_failure = read_failure_details(error,stage,attempted_page)
            ending = False
        except (NetworkBlocked, asyncio.TimeoutError, BrokenPipeError, ConnectionResetError) as error:
            read_failure = read_failure_details(error,stage,attempted_page)
            stop = read_failure['code']
            ending = False
        checkpoint = None
        if pages:
            checkpoint = dict(source=self.id,sales_channel='direct',scope=CATEGORY_SCOPE if category else 'search_results',query=req.query,
                store=store.model_dump(),shop_id=raw['id'],community_id=raw.get('community_id'),
                offset=offset,next_offset=None if ending else offset+len(ordered),total_index_hits=total,
                product_ids=ordered,boundary_ids=previous,pages_read=pages,unresolved_product_ids=list(gaps),
                unresolved_reasons=gaps,stop_reason=None if stop=='request_budget' else stop)
            if category:
                checkpoint.update(category, bristol_category_head=head, bristol_category_head_verified=head_verified,
                                  bristol_category_head_variants=head_variants,
                                  bristol_category_boundary_variants=boundary_variants,
                                  bristol_category_cards=category_cards,
                                  read_at=time.time())
            if read_failure:
                checkpoint['read_failure'] = read_failure
        branch = dict(store_id=store.id,address=store.address,
            state='offers' if visible else 'no_matches' if pages else 'unavailable', matched=len(visible),
            search_pages=pages,search_rows=len(ordered),search_total=total,
            search_complete=ending and (category is None or total is not None),
            stop_reason=stop or ('end' if ending else 'offer_limit' if len(visible)>=req.per_source_limit else 'page_limit'),
            numeric_prices=len(priced),unresolved_prices=len(gaps),
            hidden_prices=sum(cause in {'price_range_only','numeric_price_missing'} for cause in gaps.values()))
        if category:
            branch.update(scope=CATEGORY_SCOPE, **category, bristol_category_head_verified=head_verified,
                          category_natural_end=ending)
        if read_failure:
            branch['read_failure'] = read_failure
        return checkpoint, branch, visible, priced, stop

    async def read_catalog(self, req):
        state = self.continuation_state
        try:
            selector = category_selector(req.query)
        except BristolReadError as error:
            return SourceResult(source=self.id,status='error',error_code=error.code,read_method='access_check',
                                browser_evidence={'read_failure':read_failure_details(error,'cursor_context')},
                                message='Укажите точное название или ID проверенной продовольственной категории «Бристоля».')
        if state is not None and ((selector is not None) != (state.get('scope') == CATEGORY_SCOPE)):
            return SourceResult(source=self.id,status='error',error_code='category_context_unverified',
                                browser_evidence={'read_failure':{'stage':'cursor_context','code':'category_context_unverified'}},
                                read_method='access_check',message='Сохранённая область каталога не совпала с запросом.')
        saved_branch_cached = self.continuation_branch is not None
        try:
            if state is not None:
                candidates = [await self.verified_saved_branch(req,state)]
            else:
                candidates = await self.nearby(req)
        except (BudgetExceeded, NetworkBlocked, asyncio.TimeoutError, BrokenPipeError, ConnectionResetError) as error:
            failure = read_failure_details(error,'saved_branch_context' if state is not None else 'store_directory')
            return SourceResult(source=self.id,
                status='partial' if isinstance(error,BudgetExceeded) else 'error' if isinstance(error,BristolReadError) else 'network_blocked',
                error_code=failure['code'],read_method='access_check',
                browser_evidence={'read_failure':failure,
                                  'failure_scope':'branch' if isinstance(error,BristolReadError) else 'source'},
                message='«Бристоль» не подтвердил адресный контекст каталога.')
        stores, branches, pagination, offers, priced = [], [], [], [], []
        stopped, failures = None, []

        def append_failure(store, category, failure):
            failures.append(failure)
            branch = dict(store_id=store.id,address=store.address,
                          state='not_checked' if failure['code']=='request_budget' else 'unavailable',
                          stop_reason=failure['code'],read_failure=failure)
            if category:
                branch.update(scope=CATEGORY_SCOPE,**category)
            branches.append(branch)

        for store,raw in candidates:
            category, stage = None, 'store_verify_before'
            if not stopped:
                try:
                    if state is None or selector is not None and saved_branch_cached:
                        await self.verify_shop(store,raw)
                    stage = 'category_menu'
                    category, menu = (await self.selected_category(selector,store,state)
                                      if selector is not None else (None,None))
                    previous_menu = (state or {}).get('bristol_food_menu') or {}
                    menu_changed = bool(menu and state and state['next_offset']
                                        and menu['fingerprint'] != previous_menu.get('fingerprint'))
                    if category is None:
                        stores.append(store)
                    if menu_changed:
                        # Pages from two different menus cannot certify the same category pass.
                        checkpoint, visible, evidence, reason = None, [], [], 'page_changed'
                        branch = dict(store_id=store.id,address=store.address,state='unavailable',
                                      stop_reason=reason,scope=CATEGORY_SCOPE,**category,
                                      read_failure={'stage':'category_menu','code':reason})
                    else:
                        stage = 'page'
                        checkpoint, branch, visible, evidence, reason = await self.read_branch(req,store,raw,state,category)
                    if category is not None:
                        if reason in {'rate_limited','http_forbidden','needs_login'}:
                            raise BristolReadError(reason,details=branch.get('read_failure'))
                        stage = 'store_verify_after'
                        await self.verify_shop(store,raw)
                        if checkpoint:
                            checkpoint['bristol_food_menu'] = menu
                        if checkpoint or reason == 'page_changed':
                            stores.append(store)
                except BudgetExceeded as error:
                    stopped = 'request_budget'
                    append_failure(store,category,read_failure_details(error,stage))
                    continue
                except CatalogAccessBlocked as error:
                    stopped = error.code
                    append_failure(store,category,read_failure_details(error,stage))
                    continue
                except (NetworkBlocked, asyncio.TimeoutError, BrokenPipeError, ConnectionResetError) as error:
                    failure = read_failure_details(error,stage)
                    if failure['code'] in {'rate_limited','http_forbidden','needs_login'}:
                        stopped = failure['code']
                    append_failure(store,category,failure)
                    continue
                else:
                    branches.append(branch)
                    if branch.get('read_failure'):
                        failures.append(branch['read_failure'])
                    offers.extend(visible)
                    priced.extend(evidence)
                    if checkpoint:
                        pagination.append(checkpoint)
                    if state is not None or reason in {'request_budget','rate_limited','http_forbidden','needs_login'}:
                        stopped = reason
                    continue
            branches.append(dict(store_id=store.id,address=store.address,state='not_checked',stop_reason=stopped))
        evidence = dict(transport='headless_camoufox_api',branches=branches,pagination=pagination,
            hidden_price_count=sum(branch.get('hidden_prices',0) for branch in branches))
        if selector is not None:
            evidence['scope'] = CATEGORY_SCOPE
        if failures:
            evidence['read_failure'] = failures[-1]
        if state is not None and stopped=='page_changed':
            evidence['pagination_restart_store_id'] = state['store']['id']
        if stopped in {'rate_limited','http_forbidden','needs_login'}:
            evidence['failure_scope'] = 'source'
        return SourceResult(source=self.id,status='partial' if stores else 'error',
            error_code=stopped or (failures[-1]['code'] if failures and not pagination else None),
            offers=offers,catalog_price_evidence=priced,stores=stores,read_method='native_browser',truncated=True,
            browser_evidence=evidence,message=('Адресная продовольственная категория «Бристоля». '
                if selector is not None else 'Адресная выдача «Бристоля» по поисковому слову. ')+
                'Цены сохранены по филиалам. КБЖУ, полный ассортимент и физические остатки неизвестны.')


class BristolPromotions(Bristol):
    """Native food/household promotion feeds, one windowless session per job."""
    async def search(self, req):
        self.deadline = time.monotonic() + max(1, req.budget_seconds - 20)
        return await super().search(req)

    async def read_catalog(self, req):
        deadline = getattr(self, 'deadline', time.monotonic() + req.budget_seconds - 20)
        candidates = [(s, r) for s, r in await self.nearby(req) if not req.store_ids or s.id in req.store_ids]
        data = await self.api('/api/v2/promo/catalog/categories')
        categories = [c for c in data.get('promo_categories', [])
                      if c.get('name') in {'Продукты и напитки', 'Промтовары'} and c.get('id') is not None]
        if len(categories) != 2 or len({c['id'] for c in categories}) != 2 or {c['name'] for c in categories} != {'Продукты и напитки', 'Промтовары'}:
            raise NetworkBlocked('Категории каталога изменились.')
        offers, checks = [], []
        next_store, stop = req.store_offset, None
        for index, (store, raw) in enumerate(candidates[req.store_offset:req.store_offset + req.max_stores], req.store_offset):
            check = dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                         sales_channel='direct', state='unavailable', observed_at=now())
            feeds, branch_offers = [], {}
            try:
                card = await self.api('/api/v2/shops/' + str(raw['id']))
                if str((card.get('shop') or {}).get('number')) != store.id:
                    raise NetworkBlocked('Выбран другой филиал.')
                for category in categories:
                    seen, pages, hidden, reason, ended = set(), 0, 0, 'page_limit', False
                    page = req.page_offset // 24 + 1
                    for page in range(page, page + req.max_pages):
                        budget = current_budget.get()
                        if time.monotonic() >= deadline or budget and budget.used >= budget.limit:
                            reason, stop = 'budget', 'budget'
                            break
                        result = await self.api('/api/v3/products', shop_number=store.id,
                            community_id=raw.get('community_id'), category_id=category['id'], page=page,
                            count=24, promo=True, remnants_in_shop='В наличии')
                        rows = result.get('promo_products')
                        if result.get('category_name') != category['name'] or not isinstance(rows, list):
                            raise NetworkBlocked('Категория ответа не совпадает с выбранной.')
                        pages += 1
                        ids = [str(p.get('id')) for p in rows if p.get('id') is not None]
                        if len(ids) != len(rows) or len(set(ids)) != len(ids) or seen.intersection(ids):
                            reason = 'overlapping_page'
                            break
                        seen.update(ids)
                        for product in rows:
                            offer = product_offer(product, store, raw['id'], 'products')
                            if offer:
                                branch_offers[offer.id] = offer
                            else:
                                hidden += 1
                        if len(rows) < 24:
                            reason, ended = 'end', True
                            break
                    feeds.append(dict(category_id=category['id'], category_name=category['name'],
                        pages_read=pages, unique_rows=len(seen), hidden_rows=hidden,
                        complete=ended and req.page_offset == 0, reached_end=ended,
                        next_offset=None if ended else req.page_offset + len(seen),
                        stop_reason=reason))
                    if stop:
                        break
                check['state'] = 'offers' if branch_offers else 'no_matches'
            except (NetworkBlocked, BudgetExceeded) as error:
                check['error'] = type(error).__name__
                stop = 'budget' if isinstance(error, BudgetExceeded) else stop
            offers.extend(branch_offers.values())
            # An error is not an empty feed. Preserve partial prices and the
            # uncompleted category explicitly; never mark those feeds complete.
            incomplete = [f['next_offset'] for f in feeds if f['next_offset'] is not None]
            all_ended = len(feeds) == len(categories) and all(f['reached_end'] for f in feeds) and not check.get('error')
            check['scan'] = dict(kind='published_promotions', categories=feeds,
                complete=all_ended and req.page_offset == 0,
                pages_read=sum(f['pages_read'] for f in feeds), unique_rows=sum(f['unique_rows'] for f in feeds),
                total_reported=None, payable_offers=len(branch_offers), future_rows=0,
                from_offset=req.page_offset, next_offset=None if all_ended else min(incomplete, default=req.page_offset),
                stop_reason=None if all_ended else stop or check.get('error') or
                    next((f['stop_reason'] for f in feeds if not f['reached_end']), 'not_checked'), excludes_alcohol=True)
            checks.append(check)
            next_store = index + 1
            if stop:
                break
        for store, _ in candidates[next_store:]:
            checks.append(dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                sales_channel='direct', state='not_checked', observed_at=now()))
        return SourceResult(source=self.id, status='partial', offers=offers, stores=[s for s, _ in candidates],
            observed_at=now(), read_method='native_browser', truncated=True,
            browser_evidence={'transport':'headless_camoufox_api', 'scope':'published_promotions',
                'branches':checks, 'known_branches':len(candidates), 'stop_reason':stop,
                'next_store_offset':next_store if next_store < len(candidates) else None},
            message='Адресные акции Бристоля: продукты, напитки и промтовары. Скрытые цены исключены. '
                    'Это не полный ассортимент; КБЖУ и физические остатки неизвестны.')
