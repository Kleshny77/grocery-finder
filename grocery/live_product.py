"""Fresh exact-SKU prices across nearby branches; independent of browser cookies."""
import asyncio
import re
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

from .jobs import SearchJobs
from .models import Nutrition, Offer, SearchRequest, now
from .normalize import clean, finalize_offer, number, nutrition_energy_conflicts
from .product_links import magnit_product_url
from .progress import current_progress
from .providers import (Magnit, extract_nutrition, magnit_multibuy_badge, magnit_price_expiry, magnit_regular_price,
                        magnit_stock, magnit_various_manufacturers, magnit_weighted_price, set_magnit_nutrition, store_model)
from .discounts import price_is_current
from .magnit_promotions import magnit_bundle
from .zones import location_for
from .product_media import attach_photo,gallery_urls,image_url,x5_image_urls

MAX_STORES = 80


def product_content(data, product_id):
    """Product media is independent of the selected branch's stock/price."""
    if str(data.get('id')) != product_id or not clean(data.get('name')):
        raise ValueError('Ответ не подтвердил товар')
    images=list(dict.fromkeys(u for url in gallery_urls(data) if (u:=image_url('magnit',url))))
    sections = []
    for item in data.get('details') or []:
        if item.get('type') == 'stringType' and item.get('value'):
            sections.append({'title': clean(item.get('name')), 'text': clean(item['value'])})
        elif item.get('type') == 'tableType':
            sections.append({'title': clean(item.get('name')), 'rows': [
                {'name': clean(p.get('name')), 'value': clean(p.get('value'))}
                for p in item.get('parameters', []) if p.get('name') and p.get('value') is not None]})
    ratings = data.get('ratings') or {}
    manufacturer_varies = magnit_various_manufacturers(data)
    nutrition = Nutrition() if manufacturer_varies else extract_nutrition(data)
    energy_conflicts = nutrition_energy_conflicts(nutrition)
    if energy_conflicts:
        nutrition = Nutrition()
    return {'id': product_id, 'name': clean(data['name']), 'images': images[:20],
            'sections': sections, 'rating': number(ratings.get('rating')),
            'ratings_count': number(ratings.get('scoresCount')), 'nutrition':nutrition.model_dump(),
            **({'nutrition_conflicting':True} if energy_conflicts else {}),
            **({'manufacturer_varies':True} if manufacturer_varies else {}), 'observed_at': now()}


def x5_product_content(data, product_id):
    from .x5 import native_nutrition
    if isinstance(data.get('data'), dict):
        data = data['data']
    if str(data.get('plu') or data.get('id')) != product_id or not clean(data.get('name')):
        raise ValueError('Ответ не подтвердил товар')
    images=list(dict.fromkeys(u for url in x5_image_urls(data) if (u:=image_url('pyaterochka',url))))
    sections = []
    for title, field in [('Описание', 'description'), ('Состав', 'ingredients')]:
        if data.get(field):
            sections.append({'title': title, 'text': clean(data[field])})
    nutrients = {'белки', 'жиры', 'углеводы', 'энергетическая ценность'}
    attributes = [{'name': clean(a.get('name')), 'value': clean(str(a['value']) + ' ' + (a.get('uom') or ''))}
        for a in data.get('attributes') or [] if a.get('name') and a.get('value') is not None
        and clean(a['name']).lower() not in nutrients]
    if attributes:
        sections.append({'title': 'Характеристики', 'rows': attributes})
    nutrition = native_nutrition(data)
    if nutrition.basis == '100g':
        rows = [{'name': title, 'value': f'{value:g} {unit}'} for title, value, unit in [
            ('Энергетическая ценность', nutrition.kcal, 'ккал'), ('Белки', nutrition.protein, 'г'),
            ('Жиры', nutrition.fat, 'г'), ('Углеводы', nutrition.carbs, 'г'), ('Клетчатка', nutrition.fiber, 'г')]
            if value is not None]
        if rows:
            sections.append({'title': 'Пищевая ценность на 100 г', 'rows': rows})
    rating = data.get('rating') or {}
    return {'id': product_id, 'name': clean(data['name']), 'package_quantity': clean(data.get('package_quantity')),
        'images': images[:20], 'sections': sections, 'rating': number(rating.get('rating_average')),
        'ratings_count': number(rating.get('rates_count')), 'nutrition':nutrition.model_dump(), 'observed_at': now()}


async def read_x5_product(transport, product_id, store):
    from .background_x5 import BackgroundX5
    reader = BackgroundX5(transport)

    async def read(active):
        data = await active.get(f'https://5d.5ka.ru/api/catalog/v2/stores/{store}/products/{product_id}',
            mode='store', include_restrict='true')
        return x5_product_content(data, product_id)

    result = await reader.operation(SearchRequest(query=product_id, pyaterochka_store=store), read)
    if not isinstance(result, dict) or result.get('id') != product_id:
        raise ValueError('Не удалось прочитать карточку Пятёрочки')
    return result


def parse_branch(data, product_id, store, store_type, *, verified_bundle=None, observed_at=None):
    row = {'store': store.model_dump(), 'observed_at': observed_at or now(), 'status': 'context_mismatch', 'offer': None}
    if (str(data.get('id')) != product_id or str(data.get('storeCode')) != store.id
            or str(data.get('catalogType', '1')) != '1'):
        return row
    if data.get('pageUrl'):
        q = parse_qs(urlsplit(data['pageUrl']).query)
        if any(q.get(k) not in (None, [v]) for k, v in {'shopCode': store.id, 'shopType': store_type, 'catalogType': '1'}.items()):
            return row
    name = clean(data.get('name'))
    if name:
        row['product_name'] = name
    manufacturer_varies = magnit_various_manufacturers(data)
    if manufacturer_varies:
        row['manufacturer_varies'] = True
    stock, availability = magnit_stock(data)
    row['availability'] = 'available' if availability == 'confirmed' else availability
    if availability != 'unknown':
        row.update(stock=stock, stock_observed_at=row['observed_at'], stock_evidence='magnit_branch_response')
    if availability == 'unavailable':
        row['status'] = 'unavailable'
        return row
    condition = magnit_multibuy_badge(data)
    bundle = magnit_bundle(data, verified=verified_bundle) if condition else None
    if condition and not bundle:
        row.update(status='quantity_required', condition=condition)
        return row
    weighted = bool((data.get('weighted') or {}).get('isWeighted'))
    weighted_quote = magnit_weighted_price(data) if weighted else None
    if weighted and not weighted_quote:
        row['status'] = 'unsupported_price_basis'
        return row
    raw_price = number(data.get('price'))
    if not name or (not weighted_quote and (not raw_price or raw_price <= 0)):
        row['status'] = 'price_missing'
        return row
    price_basis, price = weighted_quote or ('package', raw_price / 100)
    regular = magnit_regular_price(data) if not weighted else None
    expires = magnit_price_expiry(data) if not weighted and not bundle else None
    if not price_is_current(expires):
        row['status'] = 'expired_price'
        return row
    offer = Offer(id=product_id, source='magnit', sales_channel='magnit_in_store',
        name=name, price_basis=price_basis, price_rub=bundle[0] if bundle else price,
        regular_price_rub=regular,
        price_valid_until=expires,
        quantity_promotion=bundle[1] if bundle else None,
        store=store, store_context_verified=True, fulfillment='pickup', stock=stock,
        stock_observed_at=row.get('stock_observed_at'), stock_evidence=row.get('stock_evidence'),
        availability=availability,
        requires_loyalty=not bundle and any('карт' in clean(b.get('text')).lower() for b in data.get('badges', [])),
        observed_at=row['observed_at'],
        url=magnit_product_url(product_id, store.id, store_type, data),
        evidence_urls=[f'https://magnit.ru/webgate/v2/goods/{product_id}/stores/{store.id}?storetype={store_type}&catalogtype=1'])
    set_magnit_nutrition(offer, data, manufacturer_varies=manufacturer_varies)
    finalize_offer(offer)
    attach_photo(offer,product_id,name,gallery_urls(data),row['observed_at'])
    row.update(status='priced', offer=offer.model_dump())
    return row


async def read_nearby(transport, request):
    product_id = request.query
    if not re.fullmatch(r'[0-9]{2,14}', product_id):
        raise ValueError('Некорректный артикул')
    reader = Magnit(transport)
    raw, map_truncated = await reader.store_payload(request)
    local = {}
    for s in raw:
        code = str((s.get('externalId') or {}).get('storeCode') or '')
        pos = s.get('coordinates') or {}
        if not code.isdigit():
            continue
        store = store_model(code, 'Магнит', s.get('address'), pos.get('latitude'), pos.get('longitude'), request)
        if store.address and store.distance_m is not None and store.distance_m <= request.location.radius_m:
            local[code] = (store, Magnit.OFFLINE_TYPES.get(s.get('storeTypeV2')))
    stores = sorted(local.values(), key=lambda x: x[0].distance_m)
    rows = {s.id: {'store': s.model_dump(), 'status': 'not_checked', 'offer': None} for s, _ in stores}
    disputes = Magnit.price_disputes()
    sem = asyncio.Semaphore(4)
    progress = current_progress.get()

    def result():
        ordered = sorted(rows.values(), key=lambda r: (r['status'] != 'priced',
            (r.get('offer') or {}).get('price_basis', ''),
            (r.get('offer') or {}).get('price_rub', float('inf')), r['store']['distance_m']))
        counts = Counter(r['status'] for r in ordered)
        names = [r['product_name'] for r in ordered if r.get('product_name')]
        return {'status': 'complete', 'source': 'magnit', 'product_id': product_id,
            'name': names[0] if names else f'Товар Магнит · {product_id}',
            'location': request.location.model_dump(), 'branches': ordered,
            'coverage': {'map_found': len(stores), 'checked': len(stores) - counts['not_checked'],
                'priced': counts['priced'], 'unavailable': counts['unavailable'],
                'unknown': len(stores) - counts['priced'] - counts['unavailable'],
                'truncated': map_truncated or len(stores) > MAX_STORES, 'statuses': dict(counts)},
            'generated_at': now(), 'price_scope': 'В магазине', 'cache_hit': False}

    async def read(store, store_type):
        if store_type is None:
            rows[store.id]['status'] = 'unsupported_format'
        elif (store.id, product_id) in disputes:
            rows[store.id]['status'] = 'price_conflict'
        else:
            try:
                async with sem:
                    data = await transport.json(f'https://magnit.ru/webgate/v2/goods/{product_id}/stores/{store.id}',
                        params={'storetype': store_type, 'catalogtype': '1'})
                rows[store.id] = parse_branch(data, product_id, store, store_type)
            except Exception:
                # A request failure is not evidence that a product is unavailable.
                rows[store.id]['status'] = 'request_failed'
                rows[store.id]['observed_at'] = now()
        if progress is not None:
            partial = result()
            partial['status'] = 'running'
            progress.update(phase='reading_branches', completed_stores=partial['coverage']['checked'],
                total_stores=len(stores), partial=partial)

    if progress is not None:
        progress.update(phase='reading_branches', completed_stores=0, total_stores=len(stores), partial=result())
    await asyncio.gather(*(read(s, t) for s, t in stores[:MAX_STORES]))
    return result()


def install(app, engine):
    runtime=getattr(engine.transport,'runtime',None)
    product_jobs = SearchJobs(lambda request: read_nearby(engine.transport, request), capacity=2, ttl_seconds=600,storage_path=runtime/'product-jobs.sqlite3' if runtime else None)

    @app.get('/products/magnit/{product_id}', response_class=HTMLResponse)
    @app.get('/products/pyaterochka/{product_id}', response_class=HTMLResponse)
    async def page(product_id: str):
        if not re.fullmatch(r'[0-9]{2,14}', product_id):
            raise HTTPException(400, 'Некорректный артикул')
        return HTMLResponse(Path(__file__).with_name('live_product.html').read_text(), headers={'Cache-Control': 'no-store'})

    @app.get('/api/products/pyaterochka/{product_id}/detail')
    async def x5_detail(product_id: str, store: str = Query('37PB', pattern=r'^[A-Z0-9]{4}$')):
        if not re.fullmatch(r'[0-9]{2,14}', product_id):
            raise HTTPException(400, 'Некорректный артикул')
        try:
            content = await asyncio.wait_for(read_x5_product(engine.transport, product_id, store), timeout=70)
        except Exception:
            raise HTTPException(502, 'Не удалось загрузить фото и описание Пятёрочки. Попробуй ещё раз.') from None
        return JSONResponse(content, headers={'Cache-Control': 'no-store'})

    @app.get('/api/products/magnit/{product_id}/detail')
    async def detail(product_id: str, store: str = Query('774882', pattern=r'^[0-9]{1,12}$'),
                     store_type: str = Query('1', pattern=r'^(?:[1-6]|8|9|13|16)$')):
        if not re.fullmatch(r'[0-9]{2,14}', product_id):
            raise HTTPException(400, 'Некорректный артикул')
        try:
            data = await asyncio.wait_for(engine.transport.json(
                f'https://magnit.ru/webgate/v2/goods/{product_id}/stores/{store}',
                params={'storetype': store_type, 'catalogtype': '1'}), timeout=20)
            content = product_content(data, product_id)
        except Exception:
            raise HTTPException(502, 'Магнит не вернул карточку товара. Попробуй ещё раз.') from None
        return JSONResponse(content, headers={'Cache-Control': 'no-store'})

    @app.post('/api/products/magnit/{product_id}/start')
    async def start(product_id: str, radius_m: int = Query(3000, ge=100, le=3000),
                    zone: str = Query('home', pattern='^(home|pokra)$')):
        if not re.fullmatch(r'[0-9]{2,14}', product_id):
            raise HTTPException(400, 'Некорректный артикул')
        request = SearchRequest(query=product_id, sources=['magnit'], location=location_for(zone, radius_m),
            mode='price', refresh=True, verified_only=True, allow_loyalty=True, budget_seconds=35, max_requests=90)
        return JSONResponse(await product_jobs.start(request, wait_seconds=0), headers={'Cache-Control': 'no-store'})

    @app.get('/api/product-jobs/{job_id}')
    async def poll(job_id: str):
        if not re.fullmatch(r'[a-f0-9]{32}', job_id):
            raise HTTPException(400, 'Некорректное задание')
        return JSONResponse(await product_jobs.poll(job_id, wait_seconds=5), headers={'Cache-Control': 'no-store'})

    return product_jobs
