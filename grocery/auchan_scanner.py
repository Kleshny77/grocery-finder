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


def scanner_price_failure(payload, detail, store):
    row = payload.get('data') or {}
    ean = str(detail.get('mainEan') or '')
    # The web detail's stock and price are deliberately never imported.
    if str((detail.get('stock') or {}).get('storeId')) != store.id:
        return 'detail_store_context_mismatch'
    if not re.fullmatch(r'\d{8,14}', ean):
        return 'detail_ean_unverified'
    if str(row.get('ean')) != ean:
        return 'scanner_ean_mismatch'
    if not detail.get('gimaId') or str(row.get('gima_id')) != str(detail['gimaId']):
        return 'scanner_identity_mismatch'
    if row.get('showcase_type') != 'offline' or row.get('product_type_id') != 1:
        return 'scanner_channel_unverified'
    if detail.get('isAdult') or not detail.get('code'):
        return 'product_not_supported'
    if ((detail.get('price') or {}).get('per') != 'item'
            or number(detail.get('basketStep')) not in (None, 1)):
        return 'price_unit_unverified'
    price = number(row.get('price'))
    # Discount terms are not yet verified from a live discounted scanner card.
    # A regular/reference price must not become a made-up payable promotion.
    if not price or price <= 0:
        return 'scanner_price_missing'
    if row.get('discount') is not None:
        return 'discount_terms_unverified'
    return None


def parse_scanner_product(payload, detail, store, req, stamp):
    if scanner_price_failure(payload, detail, store):
        return None
    row = payload['data']
    ean = str(detail['mainEan'])
    price = number(row['price'])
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
        directory = {s.id: (s, clean(r.get('store_format')) or None) for r in raw if isinstance(r, dict)
                     if (s := parse_store(r, req)) and s.distance_m <= req.location.radius_m}
        targets = sorted(directory.values(), key=lambda entry: entry[0].distance_m)[:6]
        if not targets:
            return None

        sem = asyncio.Semaphore(2)
        offers = []
        cap = min(req.per_source_limit, 12)

        def failed(branch, reason):
            failures = branch['price_failures']
            failures[reason] = failures.get(reason, 0) + 1

        async def read_candidates(store, store_format):
            branch = dict(store_id=store.id, address=store.address, store_format=store_format,
                          sales_channel='auchan_store_scanner', scanner_responses=0, unknown_eans=0, errors=0,
                          price_failures={})
            async with sem:
                try:
                    r = await self.t.http.post(API+'/search',
                        params={'merchantId':store.id}, json={'query':req.query})
                    r.raise_for_status()
                    data = r.json()
                    groups = data.get('items')
                    if not isinstance(groups, list):
                        raise ValueError('Формат поиска кандидатов Ашана изменился.')
                except BudgetExceeded:
                    branch['stop_reason'] = 'request_budget'
                    failed(branch, 'request_budget')
                    return branch, []
                except Exception:
                    branch['errors'] += 1
                    failed(branch, 'candidate_search_failed')
                    return branch, []
            received = [p for group in groups if isinstance(group, dict) for p in (group.get('products') or [])]
            rows = [p for p in received if isinstance(p, dict) and p.get('code') and p.get('gimaId')]
            if len(received) > len(rows):
                branch['price_failures']['candidate_identity_unverified'] = len(received) - len(rows)
            if not received and (number(data.get('products_counter')) or 0) > 0:
                failed(branch, 'candidate_rows_missing')
            unique = {}
            categories = {}
            for row in rows:
                sku = str(row['gimaId'])
                unique.setdefault(sku, row)
                codes = row.get('categoryCodes')
                if not isinstance(codes, list):
                    continue
                for code in codes:
                    if isinstance(code, str) and code:
                        categories.setdefault(code, set()).add(sku)
            branch['search_window'] = {
                'source_reported_count': data.get('products_counter'),
                'unique_candidate_skus': len(unique),
                'category_candidate_counts': {code: len(ids) for code, ids in sorted(categories.items())},
            }
            return branch, list(unique.values())[:cap]

        async def candidate(store, branch, row):
            async with sem:
                stage = 'detail'
                try:
                    r = await self.t.http.get(API+'/catalog/product-detail',
                        params={'code':row['code'],'merchantId':store.id})
                    r.raise_for_status()
                    detail = r.json()
                    ean = str(detail.get('mainEan') or '')
                    reason = ('detail_identity_mismatch' if str(detail.get('gimaId')) != str(row['gimaId']) else
                              'detail_store_context_mismatch' if str((detail.get('stock') or {}).get('storeId')) != store.id else
                              'detail_ean_unverified' if not re.fullmatch(r'\d{8,14}', ean) else None)
                    if reason:
                        branch['errors'] += 1
                        failed(branch, reason)
                        return
                    stage = 'scanner'
                    r = await self.t.http.post(SCANNER, json={
                        'ean':int(ean),'merchant_id':int(store.id),'is_employee':False})
                    if r.status_code == 404:
                        branch['unknown_eans'] += 1
                        failed(branch, 'scanner_ean_not_found')
                        return
                    r.raise_for_status()
                    branch['scanner_responses'] += 1
                    payload = r.json()
                    reason = scanner_price_failure(payload, detail, store)
                    if reason:
                        failed(branch, reason)
                        return
                    offer = parse_scanner_product(payload, detail, store, req, now())
                    if offer:
                        offers.append(offer)
                    else:
                        failed(branch, 'query_not_matched')
                except BudgetExceeded:
                    branch['stop_reason'] = 'request_budget'
                    failed(branch, 'request_budget')
                except Exception:
                    branch['errors'] += 1
                    failed(branch, stage+'_read_failed')

        pages = await asyncio.gather(*(read_candidates(*target) for target in targets))
        # A small request budget should still reach the first candidates of each branch.
        await asyncio.gather(*(candidate(store, branch, rows[i])
                               for i in range(cap) for (store, _), (branch, rows) in zip(targets, pages)
                               if i < len(rows)))
        branches = [branch for branch, _ in pages]
        for branch in branches:
            count = sum(o.store.id == branch['store_id'] for o in offers)
            branch.update(state='offers' if count else 'unavailable' if branch['errors']
                          else 'not_checked' if branch.get('stop_reason')
                          else 'prices_unverified' if branch['price_failures'] or branch.get('search_window', {}).get('unique_candidate_skus')
                          else 'no_matches',
                          offers=count, observed_at=now())
        return SourceResult(source='auchan',status='partial',offers=offers,stores=[store for store, _ in targets],
            truncated=True,read_method='api',browser_evidence={'transport':'http_native_scanner','scope':'search_results',
                                                               'branches':branches},
            message='Цены нативного сканера Ашана для конкретных физических филиалов. '
                    'До 12 кандидатов из поиска каждого филиала; EAN и GIMA сверены в каждом ответе. '
                    'Остаток, полнота ассортимента и условия карточек со скидкой пока неизвестны; '
                    'непроверенные скидочные карточки пропускаются.')
