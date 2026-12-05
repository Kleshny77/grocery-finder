"""Address-scoped Fresh catalog over one short-lived headless API session."""
from __future__ import annotations

from urllib.parse import parse_qs, quote, urlsplit

from .budget import BudgetExceeded
from .models import Offer, SourceResult, now
from .normalize import amount_from_name, clean, finalize_offer
from .ozon_fresh import BASE, COMPOSER, parse_product, parse_product_fields, parse_product_price, parse_tiles, widgets
from .product_media import attach_photo
from .ranking import normalized_address, relevance
from .transport import NetworkBlocked
from .background_worker import (BackgroundCatalogWorker, CatalogAccessBlocked,
                                CatalogFormatError, response_http_status)


def selected_address(data, expected):
    """Only the retailer's selected text cell proves the address, never our input."""
    expected_key = normalized_address(expected)
    if not any(c.isdigit() for c in expected_key) or not any(c.isalpha() for c in expected_key):
        return None
    candidates = {}
    for state in widgets(data, 'addressBookBarWeb'):
        custom = state.get('customCell')
        cells = custom.get('cells') if isinstance(custom, dict) else None
        if not isinstance(cells, list):
            continue
        for cell in cells:
            if not isinstance(cell, dict) or cell.get('type') != 'text':
                continue
            text = cell.get('text')
            value = text.get('text') if isinstance(text, dict) else None
            if not isinstance(value, str):
                continue
            address = clean(value)
            key = normalized_address(address)
            if any(c.isdigit() for c in key) and any(c.isalpha() for c in key):
                candidates[key] = address
    # A cached address elsewhere in the widget cannot override contradictory context.
    return candidates[expected_key] if candidates.keys() == {expected_key} else None


def published_page_url(data):
    info = data.get('pageInfo')
    url = info.get('url') if isinstance(info, dict) else None
    if not isinstance(url, str) or not url:
        return None
    try:
        return urlsplit(url)
    except ValueError:
        return None


def fresh_page(data, *, sku=None, query=None):
    path = published_page_url(data)
    if path is None or path.fragment:
        return False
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


def page_boundary(data, query, current):
    """Distinguish a reported query tail from a missing or invalid paginator."""
    links = [paginator.get('nextPage') for paginator in widgets(data, 'infiniteVirtualPaginator')]
    if not links or not all(isinstance(link, str) for link in links) or len(set(links)) != 1:
        return None, 'unverified'
    link = links[0]
    if not link:
        return None, 'end_reported'
    try:
        path = urlsplit(link)
    except ValueError:
        return None, 'unverified'
    origin = published_page_url(data)
    q = parse_qs(path.query)
    if (origin is not None and not path.scheme and not path.netloc and not path.fragment
            and path.path == origin.path and path.path.startswith('/category/')
            and q.get('miniapp') == ['supermarket'] and q.get('text') == [query]
            and q.get('page') == [str(current+1)]):
        return current+1, 'next_page'
    return None, 'unverified'


def next_page_number(data, query, current):
    return page_boundary(data, query, current)[0]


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
            anchor_url = published_page_url(anchor)
            reported = parse_qs(anchor_url.query if anchor_url else '').get('page',['1'])
            if not home or reported != [str(prior)] or not fresh_page(anchor, query=req.query):
                return SourceResult(source=self.id, status='partial', error_code='context_unverified',
                    message='Ozon Fresh не подтвердил адрес или предыдущую страницу каталога.')
            if ((continuation.get('catalog_path') and continuation['catalog_path'] != anchor_url.path)
                    or [tile['id'] for tile in parse_tiles(anchor)] != saved_ids
                    or next_page_number(anchor,req.query,prior) != page_number):
                return SourceResult(source=self.id,status='partial',error_code='page_changed',
                    browser_evidence={'pagination_restart_address':home})
        if page_number>1:path+='&page='+str(page_number)
        data = await self.page(path)
        address = selected_address(data, req.location.address)
        page_url = published_page_url(data)
        returned_page=parse_qs(page_url.query if page_url else '').get('page',['1'])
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
        if continuation.get('catalog_path') and continuation['catalog_path'] != page_url.path:
            return SourceResult(source=self.id,status='partial',read_method='access_check',error_code='page_changed',
                browser_evidence={'pagination_restart_address':address},
                message='Ozon Fresh вернул другую категорию для запроса. Прежняя выдача сохранена.')
        # A continued detail slice must still belong to the same search page.
        if detail_offset and [t['id'] for t in tiles]!=continuation.get('product_ids'):
            return SourceResult(source=self.id,status='partial',read_method='access_check',error_code='page_changed',
                browser_evidence={'pagination_restart_address':address},
                message='Порядок карточек изменился; продолжение остановлено, прежние цены сохранены.')
        offers, unresolved, processed = [], [], []
        catalog_prices, card_fields = [], {}
        failure = None
        cap = min(req.per_source_limit, 20)
        observed = now()
        selected_tiles=tiles[detail_offset:detail_offset+cap]
        for tile in selected_tiles:
            detail_path = '/product/' + tile['id'] + '/?miniapp=supermarket'
            try:
                raw = await self.page(detail_path)
            except BudgetExceeded:
                failure = {'stage':'product','code':'request_budget'}
                break
            except CatalogAccessBlocked:
                # Access denial applies to this session. Keep the saved page boundary.
                raise
            except (NetworkBlocked, TimeoutError, ConnectionError) as error:
                status = response_http_status(getattr(error, 'http_status', None))
                if status in {401, 403, 429}:
                    # Preserve the session-wide access gate even for a generic
                    # HTTP exception rather than the worker's typed subclass.
                    raise CatalogAccessBlocked(status) from None
                if status == 404:
                    # A read card URL without a price is not store-stock evidence.
                    processed.append(tile['id'])
                    unresolved.append(tile['id'])
                    continue
                failure = {'stage':'product',
                           'code':'schema_changed' if isinstance(error, CatalogFormatError) else 'catalog_read_failed',
                           'product_id':tile['id']}
                if status is not None:
                    failure['http_status'] = status
                # Only a successfully read prefix may move the detail cursor.
                # The failed card remains first on the next permitted attempt.
                break
            # Revalidate each product: an address change must not contaminate results.
            if not selected_address(raw, address):
                failure = {'stage':'product','code':'address_context'}
                break
            processed.append(tile['id'])
            if not fresh_page(raw, sku=tile['id']):
                unresolved.append(tile['id'])
                continue
            stamp = now()
            fields = parse_product_fields(raw, tile['id'])
            if fields:
                card_fields[tile['id']] = {
                    'sku': tile['id'], 'name': fields['name'], 'url': BASE + detail_path,
                    'observed_at': stamp, 'selected_address': address,
                    'nutrition': fields['nutrition'].model_dump(mode='json'), 'photo_candidates': fields['images'],
                }
                price = parse_product_price(raw)
                detail = fields | price if price else None
            else:
                detail = parse_product(raw, tile['id'])
            if not detail:
                unresolved.append(tile['id'])
                continue
            amount, unit = amount_from_name(detail['name'] or tile['name'])
            offer = finalize_offer(Offer(id=tile['id'], catalog_product_id=tile['id'], source=self.id,
                name=detail['name'] or tile['name'], price_rub=detail['price'],
                regular_price_rub=detail['regular_price'], requires_loyalty=detail['requires_loyalty'],
                amount=amount, amount_unit=unit, nutrition=detail['nutrition'], url=BASE + detail_path,
                ingredients=detail.get('ingredients'), ingredients_observed_at=stamp if detail.get('ingredients') else None,
                bank_price_rub=detail.get('bank_price_rub'), bank_price_condition='Оплата картой Ozon Банка' if detail.get('bank_price_rub') else None,
                fulfillment='delivery_candidate', catalog_context_verified=True,
                catalog_verified_address=address, availability='unavailable' if detail['available'] is False else 'unknown',
                stock=None, delivery_address_verified=False, observed_at=stamp,
                evidence_urls=[BASE + path, COMPOSER + quote(detail_path, safe='')],
                warnings=['Каталог Fresh для выбранного дома. Точный остаток и условия оформления не проверялись.']))
            if detail['name']:
                attach_photo(offer, tile['id'], detail['name'], detail['images'], stamp)
            if relevance(offer, req):
                offers.append(offer)
            elif fields:
                catalog_prices.append(offer)
        following_page, boundary = page_boundary(data, req.query, page_number)
        next_detail = detail_offset + len(processed)
        if next_detail < len(tiles):
            following_page = page_number
        elif boundary == 'unverified':
            following_page = page_number
            failure = {'stage':'pagination','code':'pagination_unverified'}
        else:
            next_detail = 0
        cursor={'source':self.id,'query':req.query,'selected_address':address,'page':page_number,'detail_offset':detail_offset,
            'next_page':following_page, 'next_detail_offset':next_detail, 'catalog_path':page_url.path,
            'query_pagination_boundary':boundary, 'product_ids':[t['id'] for t in tiles],
            'processed_product_ids':processed, 'unresolved_product_ids':unresolved}
        if failure:
            cursor.update(stop_reason=failure['code'], read_failure=failure)
        return SourceResult(source=self.id, status='ok' if offers and not failure else 'partial', offers=offers,
            catalog_price_evidence=catalog_prices,
            error_code=failure['code'] if failure else None,
            observed_at=observed, read_method='native_browser', truncated=True,
            browser_evidence={'transport': 'headless_camoufox_api', 'selected_address': address,
                              'scope': 'delivery_search', 'warehouse_context': 'unknown',
                              'pagination':[cursor],
                              'ozon_card_fields': card_fields,
                              'query_pagination_boundary': boundary,
                              **({'failure_scope':'branch', 'read_failure':failure} if failure else {}),
                              'tiles_received': len(tiles), 'detail_failures': len(unresolved)
                              + int(bool(failure and failure['code'] == 'address_context')), 'detail_limit': cap},
            message=f'Прямой каталог Ozon Fresh: {address}. Страница поиска {page_number}, до {cap} карточек; '
                    'обычная цена без карты Ozon, если она указана. Условия оформления и остаток не проверялись.'
                    + (f' Карточек без подтверждённого ответа: {len(unresolved)}.' if unresolved else '')
                    + (' Подтверждённая часть сохранена. Следующий адресный ответ или переход страницы требует проверки.'
                       if failure else ''))
