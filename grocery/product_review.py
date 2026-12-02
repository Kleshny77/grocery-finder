"""Opt-in single product-page read. A mismatched variant supplies no review evidence."""
import json
import asyncio
from copy import deepcopy
from urllib.parse import urlsplit
from html.parser import HTMLParser
import httpx
from .market import identity
from .models import now
from .normalize import clean, amount_from_name, number
from .preferences import EXCLUDED_SOURCES, EXCLUDED_SALES_CHANNELS

DOMAINS = {'pyaterochka': '5ka.ru', 'perekrestok': 'perekrestok.ru', 'magnit': 'magnit.ru',
           'vkusvill': 'vkusvill.ru', 'ozon_fresh': 'ozon.ru', 'dixy': 'dixy.ru',
           'lenta': 'lenta.com', 'krasnoe_beloe': 'krasnoeibeloe.ru'}


def products(value):
    if isinstance(value, list):
        for child in value: yield from products(child)
    elif isinstance(value, dict):
        kind = value.get('@type')
        if kind == 'Product' or isinstance(kind, list) and 'Product' in kind:
            yield value
        if '@graph' in value: yield from products(value['@graph'])


class StructuredData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.active = False
        self.buffer = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.active = (dict(attrs).get('type') or '').lower() == 'application/ld+json'
            self.buffer = []

    def handle_data(self, data):
        if self.active: self.buffer.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.active:
            self.scripts.append(''.join(self.buffer))
            self.active = False


def parse_review(html, offer):
    parser = StructuredData()
    parser.feed(html)
    matches = []
    for script in parser.scripts:
        try: data = json.loads(script)
        except (ValueError, TypeError): continue
        for product in products(data):
            name = clean(product.get('name'))
            amount, unit = amount_from_name(name)
            candidate = offer.model_copy(update={'name':name, 'amount':amount, 'amount_unit':unit,
                'brand':None, 'gtin':None, 'gtin_verified':False})
            barcode = next((str(product[k]) for k in ('gtin','gtin13','gtin14','gtin12','gtin8') if product.get(k)), None)
            exact = bool(offer.gtin_verified and barcode == offer.gtin)
            if not exact:
                original = offer.model_copy(update={'gtin':None,'gtin_verified':False})
                exact = bool(identity(original) and identity(original) == identity(candidate))
            if exact: matches.append(product)
    if len(matches) != 1:
        return {'status':'variant_not_verified', 'message':'Страница не подтвердила точную разновидность и фасовку; отзывы не использованы.'}
    p = matches[0]; aggregate = p.get('aggregateRating') or {}
    if not isinstance(aggregate, dict): aggregate = {}
    rating, count = number(aggregate.get('ratingValue')), number(aggregate.get('reviewCount'))
    best = number(aggregate.get('bestRating')) or 5
    valid = rating is not None and 0 <= rating <= best and count is not None and count >= 0 and count.is_integer()
    reviews = p.get('review') or []
    if isinstance(reviews, dict): reviews = [reviews]
    if not isinstance(reviews, list): reviews = []
    entries = []
    for r in reviews[:20]:
        if not isinstance(r, dict) or not isinstance(r.get('reviewBody'), str): continue
        score = r.get('reviewRating') or {}
        if not isinstance(score, dict): score = {}
        entries.append({'text': clean(r['reviewBody'])[:1500], 'published_at': r.get('datePublished')
            if isinstance(r.get('datePublished'),str) else None,
            'rating':number(score.get('ratingValue')), 'rating_scale':number(score.get('bestRating')) or 5})
    dates = sorted({r['published_at'] for r in entries if r['published_at']})
    return {'status':'reviews_observed' if entries else 'rating_observed' if valid else 'no_review_data',
            'rating':rating if valid else None, 'rating_scale':best if valid else None,
            'review_count':int(count) if valid else None, 'published_review_dates':dates[:20],
            'reviews': entries, 'returned_review_count':len(entries),
            'reviews_period_complete':False, 'source_url':offer.url, 'observed_at':now(),
            'note':'Только опубликованные на этой карточке отзывы точной разновидности; выборка может быть неполной. Состав и качество не выводятся из оценки.'}


async def review(engine, search_id, source, offer_id):
    if not hasattr(engine.transport, 'product_review_lock'):
        engine.transport.product_review_lock = asyncio.Lock()
    async with engine.transport.product_review_lock:
        snapshot = engine._get_snapshot(search_id)
        key = (source, offer_id)
        if key in snapshot.reviews:
            return dict(deepcopy(snapshot.reviews[key]), cache_hit=True)
        result = await read_review(engine, snapshot, source, offer_id)
        if result.get('status') in {'reviews_observed', 'rating_observed', 'no_review_data'}:
            if len(snapshot.reviews) >= 32: snapshot.reviews.pop(next(iter(snapshot.reviews)))
            snapshot.reviews[key] = deepcopy(result)
        return dict(result, cache_hit=False)


async def read_review(engine, snapshot, source, offer_id):
    offers = [o for r in snapshot.results for o in r.offers if o.id == offer_id and o.source == source
        and source not in EXCLUDED_SOURCES and o.sales_channel not in EXCLUDED_SALES_CHANNELS]
    if source == 'krasnoe_beloe':
        from .kb_mobile import KBMobile
        if offers:
            offer = offers[0]
            return await KBMobile(engine.transport).reviews(offer.catalog_product_id, offer.name, offer.amount, offer.amount_unit)
        # Hidden-price products remain reviewable, without inventing a zero-price offer.
        for result in snapshot.results:
            if result.source != source: continue
            for item in (result.browser_evidence or {}).get('unpriced_products', []):
                if item.get('review_reference') != offer_id: continue
                amount, unit = amount_from_name(item.get('measure') or '')
                return await KBMobile(engine.transport).reviews(item['product_id'], item['name'], amount, unit)
    if not offers: raise ValueError('Товар не найден в разрешённых результатах.')
    offer = offers[0]
    if source in {'magnit','pyaterochka','perekrestok'}:
        from . import retailer_reviews
        return await getattr(retailer_reviews,source)(engine.transport,offer)
    if source == 'ozon_fresh':
        from .ozon_reviews import review as ozon_review
        return await ozon_review(engine.transport, offer)
    parsed = urlsplit(offer.url or '')
    host = parsed.hostname or ''
    domain = DOMAINS.get(source)
    if (not domain or not (host == domain or host.endswith('.'+domain)) or parsed.scheme != 'https'
        or parsed.username or parsed.password or parsed.port not in (None,443)):
        return {'status':'not_supported','message':'Для этой карточки нет подключённого источника отзывов.'}
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
            async with client.stream('GET', offer.url) as response:
                response.raise_for_status()
                content = bytearray()
                async for block in response.aiter_bytes():
                    content.extend(block)
                    if len(content) > 4_000_000:
                        return {'status':'unavailable','message':'Карточка превышает ограничение чтения.'}
                return parse_review(content.decode('utf-8', errors='replace'), offer)
    except (httpx.HTTPError, ValueError, TypeError):
        return {'status':'unavailable','message':'Страница не отдала проверяемые отзывы. Результат поиска цен сохранён.'}
