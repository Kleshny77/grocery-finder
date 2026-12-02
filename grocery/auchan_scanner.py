"""Anonymous native price-checker, scoped to official physical Auchan stores.

Web search supplies only candidate identities/labels. Every payable price is
read separately by EAN and the directory's external merchant ID. No customer
ID, employee flag elevation, cart, delivery router or online price fallback.
"""
import asyncio
import re
from urllib.parse import urlencode

from .auchan import API, SITE, parse_nutrition, parse_store
from .budget import BudgetExceeded
from .models import Offer, SourceResult, now
from .normalize import amount_from_name, clean, finalize_offer, number
from .ranking import relevance

DIRECTORY = 'https://mobile.auchan.ru/api/stores'
SCANNER = 'https://mobile.auchan.ru/ecom/catalog/product-by-ean'


def parse_scanner_product(payload, detail, store, req, stamp):
    row = payload.get('data') or {}
    ean = str(detail.get('mainEan') or '')
    # The web detail's stock and price are deliberately never imported.
    if (not re.fullmatch(r'\d{8,14}', ean) or str(row.get('ean')) != ean
            or not detail.get('gimaId') or str(row.get('gima_id')) != str(detail['gimaId'])
            or row.get('showcase_type') != 'offline' or row.get('product_type_id') != 1
            or detail.get('isAdult') or not detail.get('code')
            or (detail.get('price') or {}).get('per') != 'item'
            or number(detail.get('basketStep')) not in (None, 1)):
        return None
    price = number(row.get('price'))
    # Discount terms are not yet verified from a live discounted scanner card.
    # A regular/reference price must not become a made-up payable promotion.
    if not price or price <= 0 or row.get('discount') is not None:
        return None
    name = clean(detail.get('title'))
    amount, unit = amount_from_name(name)
    offer = finalize_offer(Offer(id=str(detail.get('id') or detail['gimaId']),
        catalog_product_id=str(detail['gimaId']), source='auchan',
        sales_channel='auchan_store_scanner', name=name,
        gtin=ean, gtin_verified=True, url=SITE+'/product/'+detail['code']+'/',
        price_rub=price, amount=amount, amount_unit=unit, price_basis='package',
        nutrition=parse_nutrition(detail), store=store, store_context_verified=True,
        price_context_method='native_offline_scanner_ean_merchant',
        fulfillment='pickup', availability='unknown', stock=None,
        observed_at=stamp, evidence_urls=[DIRECTORY, SCANNER,
            API+'/catalog/product-detail?'+urlencode({'code':detail['code']})],
        warnings=['Цена нативного сканера Ашана для EAN и выбранного филиала; вход не используется. '
                  'Физический остаток неизвестен. Поиск ограничен первыми 12 кандидатами; '
                  'каталог акций и весь ассортимент не подтверждены.']))
    return offer if relevance(offer, req) else None


class AuchanScanner:
    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        response = await self.t.http.get(DIRECTORY)
        response.raise_for_status()
        raw = response.json()
        if not isinstance(raw, list):
            raise ValueError('Формат списка физических магазинов Ашана изменился.')
        stores = sorted((s for r in raw if isinstance(r, dict)
                         if (s := parse_store(r, req)) and s.distance_m <= req.location.radius_m),
                        key=lambda s:s.distance_m)
        if not stores:
            return None
        # Deduplicate native directory rows, without merging different branches.
        stores = list({s.id:s for s in stores}.values())[:6]
        response = await self.t.http.post(API+'/search',
            params={'merchantId':stores[0].id}, json={'query':req.query})
        response.raise_for_status()
        groups = response.json().get('items')
        if not isinstance(groups, list):
            raise ValueError('Формат поиска кандидатов Ашана изменился.')
        rows = [r for g in groups if isinstance(g,dict) for r in g.get('products',[])
                if isinstance(r,dict) and r.get('code')]
        rows = list({r['code']:r for r in rows}.values())[:min(req.per_source_limit,12)]
        sem = asyncio.Semaphore(2)
        errors = {s.id:0 for s in stores}
        read = {s.id:0 for s in stores}
        not_found = {s.id:0 for s in stores}
        offers = []

        async def candidate(row):
            async with sem:
                try:
                    r = await self.t.http.get(API+'/catalog/product-detail',
                        params={'code':row['code'],'merchantId':stores[0].id})
                    r.raise_for_status()
                    detail = r.json()
                    ean = str(detail.get('mainEan') or '')
                    if not re.fullmatch(r'\d{8,14}',ean):
                        return
                    if str(detail.get('gimaId')) != str(row.get('gimaId')):
                        return
                except BudgetExceeded:
                    raise
                except Exception:
                    for store in stores: errors[store.id] += 1
                    return
                for store in stores:
                    try:
                        r = await self.t.http.post(SCANNER,json={
                            'ean':int(ean),'merchant_id':int(store.id),'is_employee':False})
                        if r.status_code == 404:
                            # An unknown EAN is not a statement about shelf stock.
                            not_found[store.id] += 1
                            continue
                        r.raise_for_status()
                        payload = r.json()
                        read[store.id] += 1
                        offer = parse_scanner_product(payload,detail,store,req,now())
                        if offer: offers.append(offer)
                    except BudgetExceeded:
                        raise
                    except Exception:
                        errors[store.id] += 1

        await asyncio.gather(*(candidate(row) for row in rows))
        branches = []
        for store in stores:
            count = sum(o.store.id == store.id for o in offers)
            branches.append(dict(store_id=store.id,address=store.address,
                state='offers' if count else 'unavailable' if errors[store.id] else 'no_matches',
                offers=count,scanner_responses=read[store.id],unknown_eans=not_found[store.id],
                errors=errors[store.id],sales_channel='auchan_store_scanner',observed_at=now()))
        return SourceResult(source='auchan',status='partial',offers=offers,stores=stores,
            truncated=True,read_method='api',browser_evidence={'transport':'http_native_scanner','branches':branches},
            message='Цены нативного сканера Ашана для конкретных физических филиалов. '
                    'Первые 12 кандидатов поиска; EAN и GIMA сверены в каждом ответе. '
                    'Остаток, полнота ассортимента и условия карточек со скидкой пока неизвестны; '
                    'непроверенные скидочные карточки пропускаются.')
