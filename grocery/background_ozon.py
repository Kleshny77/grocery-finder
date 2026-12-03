"""Address-scoped Fresh catalog over one short-lived headless API session."""
from __future__ import annotations

from urllib.parse import parse_qs, quote, urlsplit

from .models import Offer, SourceResult, now
from .normalize import amount_from_name, clean, finalize_offer
from .ozon_fresh import BASE, COMPOSER, parse_product, parse_tiles, widgets
from .ranking import normalized_address, relevance
from .transport import NetworkBlocked
from .background_worker import BackgroundCatalogWorker, CatalogAccessBlocked


def selected_address(data, expected):
    """Only the retailer's selected text cell proves the address, never our input."""
    expected_key = normalized_address(expected)
    if not any(c.isdigit() for c in expected_key) or not any(c.isalpha() for c in expected_key):
        return None
    for state in widgets(data, 'addressBookBarWeb'):
        for cell in (state.get('customCell') or {}).get('cells') or []:
            if cell.get('type') != 'text':
                continue
            address = clean((cell.get('text') or {}).get('text'))
            if address and normalized_address(address) == expected_key:
                return address
    return None


def fresh_page(data, *, sku=None, query=None):
    info = data.get('pageInfo') or {}
    path = urlsplit(info.get('url') or '')
    if (path.scheme or path.netloc) and (path.scheme != 'https' or path.netloc.lower() not in {'www.ozon.ru', 'ozon.ru'}):
        return False
    params = parse_qs(path.query)
    if params.get('miniapp') != ['supermarket']:
        return False
    if sku:
        return (path.path == f'/product/{sku}/' and
                any(w.get('isFresh') is True for w in widgets(data, 'webDetailSKU')))
    # Brand queries are canonically redirected to a Fresh subcategory. Keep the
    # miniapp and exact query guards; every returned SKU is independently checked
    # for isFresh and the selected home before it can become an offer.
    return path.path.startswith('/category/') and path.path.endswith('/') and params.get('text') == [query]


def next_page_number(data, query, current):
    for paginator in widgets(data, 'infiniteVirtualPaginator'):
        path=urlsplit(paginator.get('nextPage') or '')
        q=parse_qs(path.query)
        if (not path.scheme and not path.netloc and path.path.startswith('/category/')
                and q.get('miniapp')==['supermarket'] and q.get('text')==[query]
                and q.get('page')==[str(current+1)]):
            return current+1
    return None


class BackgroundOzon(BackgroundCatalogWorker):
    id, name = 'ozon_fresh', 'Ozon Fresh'
    background_http = False

    worker_name = 'ozon'

    async def page(self, path):
        return await self.read({'path': path})

    async def read_catalog(self, req):
        continuation=getattr(self,'continuation_state',{})
        page_number=continuation.get('next_page',1)
        detail_offset=continuation.get('next_detail_offset',0)
        path = '/category/supermarket-25000/?miniapp=supermarket&text=' + quote(req.query, safe='')
        prior = continuation.get('page')
        saved_ids = continuation.get('product_ids')
        if (getattr(self, 'verify_boundary', False) and prior and page_number == prior + 1 and saved_ids):
            anchor = await self.page(path + ('&page='+str(prior) if prior > 1 else ''))
            home = selected_address(anchor, req.location.address)
            reported = parse_qs(urlsplit((anchor.get('pageInfo') or {}).get('url') or '').query).get('page',['1'])
            if not home or reported != [str(prior)] or not fresh_page(anchor, query=req.query):
                return SourceResult(source=self.id, status='partial', error_code='context_unverified',
                    message='Ozon Fresh не подтвердил адрес или предыдущую страницу каталога.')
            if ([tile['id'] for tile in parse_tiles(anchor)] != saved_ids
                    or next_page_number(anchor,req.query,prior) != page_number):
                return SourceResult(source=self.id,status='partial',error_code='page_changed',
                    browser_evidence={'pagination_restart_address':home})
        if page_number>1:path+='&page='+str(page_number)
        data = await self.page(path)
        address = selected_address(data, req.location.address)
        returned_page=parse_qs(urlsplit((data.get('pageInfo') or {}).get('url') or '').query).get('page',['1'])
        if returned_page!=[str(page_number)]:
            return SourceResult(source=self.id,status='partial',read_method='access_check',error_code='pagination_ignored',
                message='Ozon не подтвердил номер страницы; продолжение остановлено.')
        if not address or not fresh_page(data, query=req.query):
            return SourceResult(source=self.id, status='partial', read_method='access_check',
                error_code='address_context' if not address else 'catalog_context',
                browser_evidence={'home_context_verified':bool(address),
                    'fresh_search_context_verified':fresh_page(data, query=req.query)},
                message='Ozon Fresh не подтвердил выбранный дом. Общий каталог исключён.' if not address
                    else 'Ozon Fresh не подтвердил поисковую страницу в режиме Fresh. Общий каталог исключён.')
        tiles = parse_tiles(data)
        # A continued detail slice must still belong to the same search page.
        if detail_offset and [t['id'] for t in tiles]!=continuation.get('product_ids'):
            return SourceResult(source=self.id,status='partial',read_method='access_check',error_code='page_changed',
                browser_evidence={'pagination_restart_address':address},
                message='Порядок карточек изменился; продолжение остановлено, прежние цены сохранены.')
        offers, unresolved = [], []
        cap = min(req.per_source_limit, 20)
        observed = now()
        selected_tiles=tiles[detail_offset:detail_offset+cap]
        for tile in selected_tiles:
            detail_path = '/product/' + tile['id'] + '/?miniapp=supermarket'
            try:
                raw = await self.page(detail_path)
            except CatalogAccessBlocked:
                # Access denial applies to this session. Keep the saved page boundary.
                raise
            except NetworkBlocked:
                unresolved.append(tile['id'])
                continue
            # Revalidate each product: an address change must not contaminate results.
            if not selected_address(raw, req.location.address) or not fresh_page(raw, sku=tile['id']):
                unresolved.append(tile['id'])
                continue
            detail = parse_product(raw, tile['id'])
            if not detail:
                unresolved.append(tile['id'])
                continue
            amount, unit = amount_from_name(detail['name'] or tile['name'])
            offer = finalize_offer(Offer(id=tile['id'], catalog_product_id=tile['id'], source=self.id,
                name=detail['name'] or tile['name'], price_rub=detail['price'],
                regular_price_rub=detail['regular_price'], requires_loyalty=detail['requires_loyalty'],
                amount=amount, amount_unit=unit, nutrition=detail['nutrition'], url=BASE + detail_path,
                ingredients=detail.get('ingredients'), ingredients_observed_at=now() if detail.get('ingredients') else None,
                bank_price_rub=detail.get('bank_price_rub'), bank_price_condition='Оплата картой Ozon Банка' if detail.get('bank_price_rub') else None,
                fulfillment='delivery_candidate', catalog_context_verified=True,
                catalog_verified_address=address, availability='unavailable' if detail['available'] is False else 'unknown',
                stock=None, delivery_address_verified=False, observed_at=now(),
                evidence_urls=[BASE + path, COMPOSER + quote(detail_path, safe='')],
                warnings=['Каталог Fresh для выбранного дома. Точный остаток и условия оформления не проверялись.']))
            if relevance(offer, req):
                offers.append(offer)
        remaining=detail_offset+len(selected_tiles)<len(tiles)
        cursor={'source':self.id,'query':req.query,'selected_address':address,'page':page_number,'detail_offset':detail_offset,
            'next_page':page_number if remaining else next_page_number(data,req.query,page_number),
            'next_detail_offset':detail_offset+len(selected_tiles) if remaining else 0,
            'product_ids':[t['id'] for t in tiles],'processed_product_ids':[t['id'] for t in selected_tiles],
            'unresolved_product_ids':unresolved}
        return SourceResult(source=self.id, status='ok' if offers else 'partial', offers=offers,
            observed_at=observed, read_method='native_browser', truncated=True,
            browser_evidence={'transport': 'headless_camoufox_api', 'selected_address': address,
                              'scope': 'delivery_search', 'warehouse_context': 'unknown',
                              'pagination':[cursor],
                              'tiles_received': len(tiles), 'detail_failures': len(unresolved), 'detail_limit': cap},
            message=f'Прямой каталог Ozon Fresh: {address}. Страница поиска {page_number}, до {cap} карточек; '
                    'обычная цена без карты Ozon, если она указана. Условия оформления и остаток не проверялись.'
                    + (f' Карточек без подтверждённого ответа: {len(unresolved)}.' if unresolved else ''))
