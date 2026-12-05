"""Native branch-specific Perekrestok retail catalog, using an isolated HTTP worker."""
import asyncio
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import time

from .background_x5 import BackgroundX5
from .background_worker import response_http_status
from .models import Nutrition, Offer, QuantityPromotion, SourceResult, Store, WeightPromotion, now
from .normalize import clean, distance, finalize_offer, number, nutrition_from_text
from .perekrestok_routes import API_VERSION
from .ranking import normalized_address, relevance
from .transport import NetworkBlocked
from .product_media import attach_photo, image_url

BASE='https://www.perekrestok.ru'
API=BASE+'/api/customer/1.4.1.0/'
MAX_CATALOG_REQUESTS=25
PEREKRESTOK_ACCESS_PAUSE_SECONDS = 15 * 60
QUANTITY_TERMS = {'basePriceType','discountPercent','finalUnitPrice','minQuantity'}
WEIGHT_BADGE = re.compile(r'[-−]\s*([0-9]{1,2}(?:[.,][0-9]{1,2})?)\s*%\s+от\s+'
                          r'([0-9]{1,3}(?:[.,][0-9]{1,3})?)\s*кг\.?',re.I)

def prioritize_branches(points, req, journal):
    """Rotate bounded reads so the far end of the radius is not starved."""
    def key(point):
        entry = journal.get('branches', {}).get('perekrestok:' + str(point['id']), {})
        attempt = entry.get('last_attempt') or {}
        stamp = (attempt.get('observed_at') if attempt.get('state') != 'not_checked' else None)
        stamp = stamp or (entry.get('last_price_example') or {}).get('observed_at') or ''
        xy = point['location']['coordinates']
        return stamp, distance(req.location.latitude, req.location.longitude, xy[1], xy[0])
    return sorted(points, key=key)

def store_model(row,req):
    xy=(row.get('location') or {}).get('coordinates') or []
    if len(xy)!=2 or not row.get('id') or not row.get('address'):raise ValueError('Incomplete branch')
    return Store(id=str(row['id']),name='Перекрёсток',address=clean(row['address']),
        latitude=xy[1],longitude=xy[0],distance_m=distance(req.location.latitude,req.location.longitude,xy[1],xy[0]))

def verify_selection(data,store,sap=None):
    selected=data.get('shop') or {}
    if (data.get('mode')!='catalog' or str(selected.get('id'))!=store.id or
        normalized_address(selected.get('address'))!=normalized_address(store.address) or
        not selected.get('sapId') or sap is not None and str(selected['sapId'])!=str(sap)):
        raise ValueError('Selected retail branch mismatch')
    return str(selected['sapId'])


def selected_store(data, point, req):
    """The selector binds today's map identity to the retail address and SAP."""
    shop=data.get('shop') or {}
    if data.get('mode')!='catalog' or str(shop.get('id'))!=str(point.get('id')):
        raise ValueError('Selected retail branch mismatch')
    if shop.get('isCatalogAvailable') is False:
        raise ValueError('Retail catalog unavailable for this branch')
    store=store_model({'id':point['id'],'address':shop.get('address'),'location':point.get('location')},req)
    verify_selection(data,store)
    return store


def retail_weight_unit(md):
    return (isinstance(md,dict) and md.get('unitName') == 'кг'
            and type(md.get('unit')) is int and md['unit'] == 2)


def retail_basis(md):
    if not isinstance(md,dict):
        return None
    unit = md.get('unitName')
    if unit == 'шт' and number(md.get('quantum')) == 1000:
        return 'package'
    ordering_fields = (md.get('quantum'), md.get('quantumStep'))
    if retail_weight_unit(md) and all(type(value) is int and value > 0 for value in ordering_fields):
        return 'kg'
    return None


def retail_quantity_promotion(tag, basis):
    condition = tag.get('discountCondition')
    if (basis != 'package' or not isinstance(condition,dict) or condition.keys() != QUANTITY_TERMS
            or condition['basePriceType'] != 'price'
            or any(tag.get(key) is not None for key in ('grossPrice','pricePerQuantum','grossPricePerQuantum'))):
        return None
    minimum = condition['minQuantity']
    raw_minimum = tag.get('discountMinimumAmount')
    percent = condition['discountPercent']
    single = tag.get('price')
    conditional = condition['finalUnitPrice']
    repeated = tag.get('unitPriceWithConditionalDiscount')
    if (type(minimum) is not int or not 2 <= minimum <= 100
            or type(raw_minimum) is not int or raw_minimum != 1000 * minimum
            or type(percent) not in (int,float) or not 0 < percent < 100
            or type(single) is not int or type(conditional) is not int or not 0 < conditional < single
            or type(repeated) is not int or repeated != conditional):
        return None
    derived = (single * (100 - Decimal(str(percent))) / 100).quantize(Decimal(1),rounding=ROUND_HALF_UP)
    if derived != conditional:
        return None
    return QuantityPromotion(price_rub=conditional / 100,minimum_quantity=minimum,
                             condition=f'При покупке от {minimum} шт.')


def price_label_texts(tag):
    labels = tag.get('labels')
    if not isinstance(labels,list):
        return []
    return [clean(text) for label in labels[:8] if isinstance(label,dict)
            and isinstance(text := label.get('text'),str) and 1 <= len(text) <= 160 and clean(text)]


def retail_weight_promotion(tag):
    condition = tag.get('discountCondition')
    labels = tag.get('labels')
    if (not isinstance(condition,dict) or condition.keys() != QUANTITY_TERMS
            or condition['basePriceType'] != 'price' or not isinstance(labels,list) or len(labels) != 1):
        return None
    text = price_label_texts(tag)
    if len(text) != 1 or not (badge := WEIGHT_BADGE.fullmatch(text[0])):
        return None
    minimum, percent, reduced = (condition[key] for key in ('minQuantity','discountPercent','finalUnitPrice'))
    single, threshold, repeated = (tag.get(key) for key in ('price','discountMinimumAmount','unitPriceWithConditionalDiscount'))
    if (type(minimum) is not int or minimum <= 0 or type(threshold) is not int or minimum != threshold
            or type(percent) not in (int,float) or not 0 < percent < 100
            or type(single) is not int or type(reduced) is not int or not 0 < reduced < single
            or type(repeated) is not int or repeated != reduced):
        return None
    badge_percent, badge_kg = (Decimal(value.replace(',','.')) for value in badge.groups())
    if badge_percent != Decimal(str(percent)) or badge_kg * 1000 != minimum:
        return None
    derived = (single * (100 - badge_percent) / 100).quantize(Decimal(1),rounding=ROUND_HALF_UP)
    if derived != reduced:
        return None
    return WeightPromotion(price_rub_per_kg=reduced/100,minimum_weight_g=minimum,condition=text[0])


def retail_price(row, md):
    tag = row.get('priceTag')
    if not product_sku(row) or not md.get('slug') or not clean(row.get('title')):
        return None, 'product_identity_missing'
    if (row.get('primaryCategory') or {}).get('isAdultContent'):
        return None, 'adult_excluded'
    if not isinstance(tag, dict):
        return None, 'ordinary_price_missing'
    price = number(tag.get('price'))
    if price is None or price <= 0:
        return None, 'ordinary_price_missing'
    minimum = tag.get('discountMinimumAmount')
    quantity = number(minimum) if minimum is not None else 0
    basis = retail_basis(md)
    promotion = None
    if quantity is None or not 0 <= quantity <= 1:
        promotion = retail_weight_promotion(tag) if basis == 'kg' else retail_quantity_promotion(tag,basis)
        if promotion is None:
            return None, 'quantity_terms_unconfirmed'
    gross = number(tag.get('grossPrice'))
    if basis is None:
        return None, 'sale_unit_unverified'
    # A separate portion quote or condition needs its own contract.
    if basis == 'kg' and (type(tag.get('price')) is not int
                         or (promotion is None and (quantity != 0 or tag.get('discountCondition')))
                         or tag.get('pricePerQuantum') is not None or tag.get('grossPricePerQuantum') is not None):
        return None, 'weighted_rate_unverified'
    return (basis, price, gross, promotion), None


def retail_availability(row):
    return {'many':'confirmed','few':'confirmed','none':'unavailable'}.get(str(row.get('balanceState')),'unknown')


def product_nutrition(data):
    features = data.get('features')
    if not isinstance(features,list):
        return Nutrition()
    fields = {'ккал':'kcal','белки':'protein','жиры':'fat','углеводы':'carbs','клетчатка':'fiber'}
    basis = 'unknown'
    nutrients = {}
    evidence = []
    for group in features:
        if not isinstance(group,dict) or not isinstance(group.get('items'),list):
            continue
        title = clean(group.get('title')) if isinstance(group.get('title'),str) else ''
        if not re.fullmatch(r'пищевая ценность\s+(?:на|в)\s+100\s*(?:г|гр|граммах|мл)',title.casefold()):
            continue
        group_basis = nutrition_from_text(title).basis
        values = {}
        labels = []
        for item in group['items']:
            if not isinstance(item,dict) or not isinstance(item.get('title'),str):
                continue
            label = clean(item['title'])
            field = fields.get(label.casefold())
            shown = item.get('displayValues')
            if not field or not isinstance(shown,list) or len(shown)!=1 or not isinstance(shown[0],str):
                continue
            unit = r'(?:\s*ккал)?' if field=='kcal' else r'\s*г'
            value = re.fullmatch(r'([0-9]{1,6}(?:[.,][0-9]{1,6})?)'+unit,clean(shown[0]).casefold())
            if value is None:
                continue
            amount = float(value[1].replace(',','.'))
            if field in values and amount!=values[field]:
                return Nutrition()
            values[field] = amount
            labels.append(f'{label} {clean(shown[0])}')
        if not values:
            continue
        if basis not in ('unknown',group_basis) or any(key in nutrients and nutrients[key]!=value for key,value in values.items()):
            return Nutrition()
        basis = group_basis
        nutrients.update(values)
        evidence.append(' · '.join([title,*labels]))
    if basis=='unknown':
        return Nutrition()
    return Nutrition(basis=basis,evidence=('Перекрёсток · '+' · '.join(evidence))[:2000],**nutrients)


def product_photo_urls(image):
    if not isinstance(image, dict):
        return []
    template = image.get("cropUrlTemplate")
    scaled = template.replace("%s", "800x800", 1) if isinstance(template, str) else None
    return list(dict.fromkeys(url for value in (scaled, image.get("publicUrl"))
                              if (url := image_url("perekrestok", value))))


def parse_product(row,store,stamp,*,rejections=None,prior=None):
    raw_master = row.get('masterData')
    md = raw_master if isinstance(raw_master, dict) else {}
    quote, reason = retail_price(row, md)
    availability = retail_availability(row)
    promotion = None
    if quote is None:
        if rejections is not None:
            rejections[reason] += 1
        if (prior is None or availability == 'unknown' or prior.catalog_product_id != product_sku(row)
                or reason not in {'ordinary_price_missing', 'quantity_terms_unconfirmed', 'weighted_rate_unverified'}
                or retail_basis(md) != prior.price_basis):
            return None
        # The price remains a dated reference. Only balanceState was observed now.
        basis, price, regular = prior.price_basis, prior.price_rub, None
        price_stamp = prior.observed_at
    else:
        basis, kopecks, gross, promotion = quote
        price, regular = kopecks / 100, gross / 100 if gross and gross > kopecks else None
        price_stamp = stamp
    nutrition = product_nutrition(row)
    warning = 'Розничный каталог выбранного магазина; точный остаток и КБЖУ не сообщены этой выдачей.'
    if nutrition.basis!='unknown':
        warning = 'Розничный каталог выбранного магазина; точный остаток этой выдачей не сообщён.'
    offer=finalize_offer(Offer(id=store.id+':'+str(md['plu']),catalog_product_id=str(md['plu']),
        source='perekrestok',name=clean(row['title']),price_rub=price,price_basis=basis,
        regular_price_rub=regular,price_is_reference_only=quote is None,
        quantity_promotion=promotion if isinstance(promotion,QuantityPromotion) else None,
        weight_promotion=promotion if isinstance(promotion,WeightPromotion) else None,
        nutrition=nutrition,
        url=BASE+'/cat/'+str((row.get('primaryCategory') or {}).get('id',0))+'/p/'+md['slug']+'-'+str(md['plu']),
        store=store,store_context_verified=True,fulfillment='pickup',observed_at=price_stamp,
        availability=availability,stock_observed_at=stamp if availability!='unknown' else None,
        stock_evidence='perekrestok_retail_feed_balance_state' if availability!='unknown' else None,
        evidence_urls=[API+'shop/'+store.id,API+'catalog/product/feed'],
        warnings=[warning]))
    if nutrition.basis!='unknown':
        offer.metrics['nutrition_observation']={'scope':'perekrestok_product_label','observed_at':stamp,
                                                'source_url':API+'catalog/product/feed','cache_hit':False}
    attach_photo(offer, md['plu'], offer.name, product_photo_urls(row.get('image')), stamp)
    return offer


def product_sku(row):
    master_data = row.get('masterData')
    plu = master_data.get('plu') if isinstance(master_data, dict) else None
    return str(plu) if type(plu) in (str,int) and plu else None


def has_saved_retail_identity(offer):
    sku = offer.catalog_product_id or ''
    store = offer.store
    return (offer.sales_channel == 'direct' and offer.store_context_verified and store is not None
            and store.id.isascii() and store.id.isdecimal() and sku.isascii() and sku.isdecimal()
            and offer.id == store.id + ':' + sku)


def product_categories(rows):
    """Keep distinct SKU/category links from this retail feed."""
    categories = {}
    for row in rows:
        sku = product_sku(row)
        if sku is None:
            continue
        observed = categories.setdefault(sku, set())
        category = row.get('primaryCategory')
        category_id = category.get('id') if isinstance(category, dict) else None
        if type(category_id) in (str, int) and category_id and str(category_id) != '0':
            observed.add(str(category_id))
    return {sku: sorted(ids) for sku, ids in categories.items()}


def search_result_counts(rows):
    """Count what this branch returned within the requested search windows."""
    categories = product_categories(rows)
    identified_rows = sum(product_sku(row) is not None for row in rows)
    return {
        'scope': 'search_results',
        'rows_returned': len(rows),
        'unique_skus_returned': len(categories),
        'duplicate_sku_rows': identified_rows - len(categories),
        'rows_without_sku': len(rows) - identified_rows,
        'observed_category_ids': sorted({category for ids in categories.values() for category in ids}),
        'skus_without_category': sum(not ids for ids in categories.values()),
    }


def retail_search_page(data, sap, page):
    """Verify the addressed window independently of its continuation flag."""
    pager, items = data.get('paginator'), data.get('items')
    if (str(data.get('sapId')) != sap or not isinstance(pager, dict)
            or type(pager.get('current')) is not int or pager['current'] != page
            or not isinstance(items, list) or not all(isinstance(item, dict) for item in items)):
        raise ValueError('Search ignored selected branch or pagination')
    has_next = pager.get('nextPageExists')
    if type(has_next) is not bool or (has_next and not items):
        has_next = None
    return items, has_next


def perekrestok_access_retry_after(runtime):
    try:
        until = json.loads((runtime/'background-perekrestok-cooldown.json').read_text()).get('until',0)
    except (OSError,ValueError,AttributeError):
        return 0
    return until if type(until) in {int,float} and 0 < until < float('inf') else 0


def startup_evidence(report):
    """Keep startup diagnostics without URLs, response content or headers."""
    error = report.get('error')
    if error not in ('bootstrap_incomplete', 'access_blocked', 'worker_failed'):
        return None
    statuses = report.get('bootstrap_status')
    evidence = {'error':error,'navigation_status':response_http_status(report.get('navigation_status')),
                'bootstrap_status':[status for value in statuses[-8:] if (status := response_http_status(value))]
                                   if isinstance(statuses,list) else []}
    if isinstance(trace := report.get('trace'),dict):
        counts = ('api_requests','api_responses','script_responses','script_failures','request_failures','page_errors')
        checked = {field:value for field in counts if type(value := trace.get(field)) is int and 0 <= value <= 10000}
        checked.update((field,value) for field in ('auth_present','same_origin')
                       if type(value := trace.get(field)) is bool)
        if isinstance(versions := trace.get('customer_api_versions'),list):
            checked['customer_api_versions'] = sorted({version for version in versions[:8]
                                                       if isinstance(version,str) and re.fullmatch(API_VERSION,version)})
        if checked:
            evidence['trace'] = checked
    return evidence


def catalog_failure_evidence(failure):
    evidence = {}
    if failure.get('failure_scope') in {'source', 'branch'}:
        evidence['failure_scope'] = failure['failure_scope']
    if status := response_http_status(failure.get('http_status')):
        evidence['http_status'] = status
    startup = failure.get('startup')
    if isinstance(startup, dict) and (checked := startup_evidence(startup)):
        evidence['startup'] = checked
    return evidence


class Perekrestok(BackgroundX5):
    id,name='perekrestok','Перекрёсток'
    async def rpc(self,route,method='GET',body=None):
        async with self.rpc_lock:
            if getattr(self, 'access_blocked', False):
                raise NetworkBlocked('Перекрёсток: проверка доступа; повторные запросы остановлены')
            self.access_scope = 'source' if route=='shop/points' else 'branch'
            self.access_http_status = None
            from .budget import consume
            consume()
            # Keep requests below an ordinary page interaction cadence.
            await asyncio.sleep(1.7)
            self.process.stdin.write((json.dumps(dict(route=route,method=method,body=body))+'\n').encode())
            await self.process.stdin.drain()
            started=time.monotonic()
            try:raw=await self.receive(16)
            finally:
                from .worker_limit import add_worker_time
                add_worker_time('worker_read_seconds', started)
        status = raw.get('status')
        if status != 200 or not isinstance(raw.get('data'),dict):
            self.access_http_status = status if type(status) is int and 100 <= status <= 599 else None
            self.access_blocked = self.access_http_status in {401,403,429}
            raise NetworkBlocked('Перекрёсток: '+route+' HTTP '+str(status if status is not None else 'transport_error'))
        data=raw['data'].get('content')
        if not isinstance(data,dict):raise ValueError('Invalid catalog response')
        return data

    async def search_with_worker(self,req):
        return await self._run_worker(lambda: self.read_catalog(req), ready_timeout=45)

    async def with_worker(self, operation, *, ready_timeout=45):
        from .worker_limit import catalog_slot
        async with catalog_slot(self.t.runtime, self.t.background_catalog_lock):
            return await self._run_worker(operation, ready_timeout=ready_timeout)

    async def _run_worker(self, operation, *, ready_timeout):
        from .background_worker import access_code
        from .worker_limit import add_worker_time
        runtime=self.t.runtime;path=runtime/'background-x5.json'
        self.access_blocked=False
        self.access_http_status=None
        self.access_scope='source'
        startup_issue=None
        startup=None
        self.search_deadline=time.monotonic()+85
        cooldown=runtime/'background-perekrestok-cooldown.json'
        until=perekrestok_access_retry_after(runtime)
        if until>time.time():
            return SourceResult(source=self.id,status='network_blocked',read_method='access_check',error_code='cooldown',
                message='Перекрёсток показал проверку доступа. Повторные фоновые запуски ограничены на 15 минут.')
        if not path.exists():return SourceResult(source=self.id,status='disabled',message='Фоновый транспорт не настроен.')
        config=json.loads(path.read_text())
        if not config.get('enabled'):return SourceResult(source=self.id,status='disabled',message='Фоновый транспорт отключён.')
        env={k:v for k,v in os.environ.items() if not any(s in k.upper() for s in ('API_KEY','TOKEN','PASSWORD'))}
        fd=os.open(runtime/'background-perekrestok.log',os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600);os.fchmod(fd,0o600)
        try:
            with os.fdopen(fd,'ab') as log:
                started=time.monotonic()
                self.process=await asyncio.create_subprocess_exec(config['python'],
                    str(Path(__file__).resolve().parents[1]/'background-perekrestok-worker.py'),config['browser'],
                    str(runtime.resolve()),
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=log,
                    env=env,start_new_session=True,limit=16*1024*1024)
                try:ready=await self.receive(ready_timeout)
                finally:add_worker_time('worker_startup_seconds', started)
                if not ready.get('ready'):
                    self.access_blocked=True
                    startup = startup_evidence(ready)
                    startup_issue='catalog_layout_unverified' if ready.get('error')=='bootstrap_incomplete' else 'access_check'
                    statuses = [startup['navigation_status'], *startup['bootstrap_status']] if startup else ()
                    self.access_http_status=next((status for status in statuses if status in {401,403,429}), None)
                    raise NetworkBlocked('Не удалось запустить фоновое чтение «Перекрёстка».')
                return await operation()
        except (NetworkBlocked, ValueError, asyncio.TimeoutError, OSError) as error:
            code = (access_code(self.access_http_status, startup_issue or 'access_check') if self.access_blocked else
                    'timeout' if isinstance(error, asyncio.TimeoutError) else
                    'context_unverified' if isinstance(error, ValueError) else 'network_blocked')
            return SourceResult(source=self.id, status='network_blocked', error_code=code,
                browser_evidence={'failure_scope':self.access_scope, 'http_status':self.access_http_status,
                                  **({'startup':startup} if startup else {})},
                message='Прямой каталог Перекрёстка не прочитан.')
        finally:
            if self.access_blocked and self.access_scope=='source':
                cooldown.write_text(json.dumps({'until':time.time()+PEREKRESTOK_ACCESS_PAUSE_SECONDS}));cooldown.chmod(0o600)
            await self.close()

    async def read_saved(self, request, pairs, results):
        """Recheck only the saved SKU in its selected retail branch."""
        from .selected_refresh import context_equal

        grouped = {}
        for index, offer in pairs:
            if not has_saved_retail_identity(offer):
                results[index] = (None, 'not_supported')
                continue
            grouped.setdefault(offer.store.id, []).append((index, offer))
        if not grouped:
            return
        directory = (await self.rpc('shop/points')).get('items')
        if not isinstance(directory,list) or not all(isinstance(point,dict) for point in directory):
            raise ValueError('Missing retail branch directory')
        for store_id, pending in grouped.items():
            points = [point for point in directory if str(point.get('id'))==store_id]
            try:
                if len(points) != 1:
                    raise ValueError('Branch missing or ambiguous')
                selected = await self.rpc('delivery/mode/pickup/'+store_id,'PUT')
                store = selected_store(selected,points[0],request)
                sap = verify_selection(selected,store)
            except ValueError:
                for index,_ in pending:results[index] = (None,'context_changed')
                continue
            for index,old in pending:
                if not context_equal(old,old.model_copy(update={'store':store})):
                    results[index] = (None,'context_changed')
                    continue
                # The native feed is search-only. Missing from this page
                # leaves the saved offer unconfirmed.
                data = await self.rpc('catalog/product/feed','POST',{'filter':{'textQuery':old.name},
                    'page':1,'perPage':24,'withBestProductReviews':False})
                items = data.get('items')
                if (str(data.get('sapId')) != sap or (data.get('paginator') or {}).get('current') != 1
                        or not isinstance(items,list) or not all(isinstance(item,dict) for item in items)):
                    results[index] = (None,'context_changed')
                    continue
                matches = [item for item in items if product_sku(item) == old.catalog_product_id]
                if not matches:
                    results[index] = (None, 'sku_not_in_results')
                elif len(matches) != 1:
                    results[index] = (None, 'unconfirmed')
                else:
                    results[index] = (parse_product(matches[0], store, now(), prior=old), 'unconfirmed')

    async def read_catalog(self,req):
        deadline=min(time.monotonic()+65,getattr(self,'search_deadline',float('inf')))
        rows=(await self.rpc('shop/points')).get('items')
        if not isinstance(rows,list):raise ValueError('No shop list')
        nearby=[]
        for row in rows:
            xy=(row.get('location') or {}).get('coordinates') or []
            if len(xy)==2 and distance(req.location.latitude,req.location.longitude,xy[1],xy[0])<=req.location.radius_m:
                nearby.append(row)
        from .coverage_journal import load_journal
        runtime = getattr(getattr(self, 't', None), 'runtime', None)
        journal = load_journal(runtime / 'coverage-observations.json') if runtime else {}
        nearby = prioritize_branches(nearby, req, journal)
        states=[{'point':point,'store':None,'sap':None,'found':{},'next_page':1,'feed_rows':[],'processed_rows':[],
                 'branch':{'store_id':str(point['id']),'state':'not_checked','reason':'Каталог ещё не прочитан',
                    'rows_read':0,'price_rejection_counts':Counter(),'truncated':True}} for point in nearby]
        requests=1;current=None
        # Read one page from every nearby branch before spending the remaining
        # request budget on further pages. Each feed must echo this branch's SAP.
        while any(s['next_page'] is not None for s in states):
            progressed=False
            for state in states:
                page=state['next_page'];branch=state['branch'];code=branch['store_id']
                if page is None:continue
                needed=1 if current==code else 2
                if self.access_blocked or requests+needed>MAX_CATALOG_REQUESTS or time.monotonic()+8>deadline:
                    if branch['state']=='not_checked':
                        branch['reason']='Сайт отказал в доступе' if self.access_blocked else 'Ограничение запросов или времени; нужен отдельный поиск'
                    continue
                progressed=True
                try:
                    if current!=code:
                        requests+=1
                        selection=await self.rpc('delivery/mode/pickup/'+code,'PUT')
                        store=selected_store(selection,state['point'],req)
                        if state['store'] is not None:verify_selection(selection,state['store'],state['sap'])
                        state['store']=store;state['sap']=verify_selection(selection,store);current=code
                        branch.update(address=store.address,distance_m=store.distance_m,sap_id=state['sap'])
                    requests+=1
                    data=await self.rpc('catalog/product/feed','POST',{'filter':{'textQuery':req.query},
                        'page':page,'perPage':24,'withBestProductReviews':False})
                    items, more = retail_search_page(data, state['sap'], page)
                    stamp=now();branch['rows_read']+=len(items)
                    state['feed_rows'].extend(items)
                    processed=[];taken=0
                    for product in items:
                        taken+=1;processed.append(str((product.get('masterData') or {}).get('plu')))
                        offer=parse_product(product,state['store'],stamp,rejections=branch['price_rejection_counts'])
                        if offer and relevance(offer,req):state['found'][offer.id]=offer
                        if len(state['found'])>=req.per_source_limit:break
                    if more is None:
                        state['next_page'] = None
                        branch.update(state='offers' if state['found'] else 'unavailable',
                            reason='Источник не подтвердил продолжение выдачи.', pagination_error='pagination_unverified',
                            offers_count=min(len(state['found']),req.per_source_limit), truncated=True)
                        continue
                    rest=taken<len(items)
                    state['processed_rows'].extend(items[:taken])
                    prior=state.get('cursor',{})
                    state['cursor']={'source':self.id,'query':req.query,'store':state['store'].model_dump(),'sap_id':state['sap'],
                        'page':page,'next_page':page if rest else page+1 if more else None,'next_detail_offset':taken if rest else 0,
                        'product_ids':[str((p.get('masterData') or {}).get('plu')) for p in items],
                        'processed_product_ids':processed,
                        'initial_processed_ids':prior.get('initial_processed_ids',[])+processed,
                        'pages_read':prior.get('pages_read',0)+1}
                    state['next_page']=page+1 if more and page<5 and len(state['found'])<req.per_source_limit else None
                    branch.update(state='offers' if state['found'] else 'no_matches',reason=None,
                        offers_count=min(len(state['found']),req.per_source_limit),truncated=more or rest)
                except (NetworkBlocked,ValueError,asyncio.TimeoutError,KeyError,TypeError) as error:
                    current=None;state['next_page']=None;branch['truncated']=True
                    branch['reason']=str(error)[:180]
                    if not branch['rows_read']:branch['state']='unavailable'
            if not progressed or self.access_blocked:break
        branches=[s['branch'] for s in states]
        for state in states:
            branch = state['branch']
            branch['price_rejection_counts'] = dict(branch['price_rejection_counts'])
            branch['excluded_unit_count'] = sum(branch['price_rejection_counts'].values())
            if state['feed_rows'] or state.get('cursor'):
                state['branch']['initial_search_counts'] = search_result_counts(state['feed_rows'])
            if state.get('cursor'):
                state['cursor']['sku_categories'] = product_categories(state['processed_rows'])
        checked=sum(b['state'] in {'offers','no_matches'} for b in branches)
        offers=[o for s in states for o in list(s['found'].values())[:req.per_source_limit]]
        stores=[s['store'] for s in states if s['store'] is not None]
        return SourceResult(source=self.id,status='partial' if checked else 'network_blocked' if nearby else 'unsupported_region',
            offers=offers,stores=stores,truncated=any(b['truncated'] or b['excluded_unit_count'] for b in branches),read_method='native_browser',
            browser_evidence={'transport':'headless_camoufox_api','scope':'selected_store_retail','branches':branches,
                'pagination':[s['cursor'] for s in states if s.get('cursor')],
                'locator_total':len(rows),'locator_nearby':len(nearby),'catalog_requests':requests,
                'request_budget':MAX_CATALOG_REQUESTS},message=
                f'Перекрёсток: прямой розничный каталог {checked} из {len(nearby)} филиалов в радиусе. '
                'Сначала первая страница каждого магазина, затем дополнительные в пределах лимита. '
                'Филиал подтверждён кодом магазина в каждом ответе с ценами. Весовые товары показаны при подтверждённой цене за кг. КБЖУ не получено из этой выдачи.')
