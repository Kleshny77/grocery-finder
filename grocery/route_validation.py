"""Use the same price and availability checks for route planning and export."""
import asyncio
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx

from .budget import BudgetExceeded
from .live_product import parse_branch
from .magnit_scan import validated_page
from .models import Offer, now
from .providers import Magnit
from .purchase_mode import purchase_mode_issue
from .selected_refresh import context_equal, read_magnit, same_variant
from .wishlist import matches_selected_deal
from .discounts import checkout_prices
from .offer_state import catalog_order_unavailable, fresh_observation

REASONS = {
    'in_store_price_required': 'Для покупки в зале нет цены нужного канала',
    'excluded_channel': 'Канал исключён из поиска',
    'shopper_report_unresolved': 'Расхождение после визита',
    'store_shelf_discrepancies': 'В этом филиале недавно были расхождения с полкой или ценниками',
    'needs_refresh': 'Нужна свежая проверка цены',
    'catalog_conflict': 'Карточка и поиск филиала дают разные сведения',
    'catalog_not_reproduced': 'В поиске филиала не удалось подтвердить точный товар',
    'catalog_check_failed': 'Перепроверка каталога не завершилась',
    'catalog_insufficient_stock': 'Каталог сообщает об отсутствии или меньшем количестве',
    'catalog_order_unavailable': 'Онлайн-витрина филиала сообщает, что товар недоступен',
    'selected_terms_changed': 'Условия изменились после выбора',
    'no_discount': 'Скидка не подтверждена',
    'quantity_condition_not_met': 'Для скидки нужно больше упаковок',
    'weight_required': 'Указана цена за кг или литр; для суммы покупки нужна масса или объём',
    'store_not_verified': 'Филиал не подтверждён',
    'store_closed': 'Магазин закрыт',
    'only_low_catalog_stock': 'По данным каталога осталось 1–3 единицы',
    'weak_shelf_evidence': 'Остаток неизвестен или слишком мал для отдельного захода',
    'restricted_access': 'Общедоступный вход не подтверждён',
    'store_unreachable_at_arrival': 'Пройти по пути или зайти по расписанию не получается',
    'pedestrian_approach_unverified': 'Пешеходный маршрутизатор переносит точку слишком далеко от магазина',
}


def item_issue(item, mode, *, discounts_only):
    offer = item['offer']
    if item.get('route_issue'):
        return item['route_issue']
    if (item.get('field_feedback') or {}).get('blocks_recommendation'):
        return 'shopper_report_unresolved'
    if reason := purchase_mode_issue(offer, mode):
        return reason
    store = offer.get('store') or {}
    if offer.get('fulfillment') != 'pickup' or not offer.get('store_context_verified') or store.get('latitude') is None or store.get('longitude') is None:
        return 'store_not_verified'
    if item['observation'].get('state') == 'unavailable':
        return 'catalog_insufficient_stock'
    if catalog_order_unavailable(item['observation'].get('catalog_availability')):
        return 'catalog_order_unavailable'
    from .discounts import legacy_globus_weight_price
    if not item['price_fresh'] or offer.get('price_is_reference_only') or legacy_globus_weight_price(offer):
        return 'needs_refresh'
    if ((offer.get('source') != 'globus' and offer.get('availability') == 'unavailable')
            or (offer.get('stock') is not None and offer['stock'] < item['quantity'])):
        return 'catalog_insufficient_stock'
    quote = item.get('purchase_quote') or checkout_prices(offer,item['quantity'])
    if quote['total_rub'] is None:
        return 'weight_required' if offer.get('price_basis') in {'kg', 'liter'} else 'quantity_condition_not_met'
    if discounts_only and quote['conditional'] and not quote['actual_discount_percent']:
        return 'quantity_condition_not_met'
    if discounts_only and not item['observation']['discount_confirmed']:
        return 'no_discount'
    return None


def check_magnit(saved, detail, row, store_type, quantity):
    if row is None:
        return {'reason':'catalog_not_reproduced'}
    if row.get('pickupOnly') is True:
        return {'reason':'in_store_price_required'}
    listed = parse_branch(row, saved.id, saved.store, store_type,
                          verified_bundle=detail.quantity_promotion if detail else None)
    if listed['status'] == 'unavailable' or detail and detail.availability == 'unavailable':
        return {'reason':'catalog_insufficient_stock'}
    if not detail or not listed['offer']:
        return {'reason':'catalog_conflict'}
    listed = Offer.model_validate(listed['offer'])
    if not all(context_equal(saved, offer) and same_variant(saved, offer) for offer in (detail, listed)):
        return {'reason':'catalog_conflict'}
    if not matches_selected_deal(listed.model_dump(), detail.model_dump()):
        return {'reason':'catalog_conflict'}
    if not matches_selected_deal(saved.model_dump(), detail.model_dump()):
        return {'reason':'selected_terms_changed'}
    stocks = [offer.stock for offer in (listed, detail) if offer.stock is not None]
    stock = min(stocks) if stocks else None
    if stock is not None and stock < quantity:
        return {'reason':'catalog_insufficient_stock'}
    return {'state':'retailer_catalog_agreement', 'quantity':stock,
            'sources':[*detail.evidence_urls,'https://magnit.ru/webgate/v2/goods/search'],
            'checked_at':now(), 'shelf_verified':False}


async def verify_magnit(transport, items):
    reader = Magnit(transport)
    gate = asyncio.Semaphore(4)
    searches = {}

    async def listing(store, store_type, term):
        async with gate:
            data = await reader.post('/webgate/v2/goods/search', {
                'term':term, 'pagination':{'limit':40,'offset':0},
                'sort':{'order':'asc','type':'price'}, 'includeAdultGoods':False,
                'storeCode':store, 'storeType':store_type, 'catalogType':'1'})
            rows, _, _ = validated_page(data, store, 0, set())
        return {str(row['id']):row for row in rows}

    async def check(item):
        saved = Offer.model_validate(item['offer'])
        try:
            async with gate:
                detail = await read_magnit(transport, saved)
            if not detail:
                return {'reason':'catalog_check_failed'}
            query = parse_qs(urlsplit(detail.url or '').query)
            store_type = (query.get('shopType') or [None])[0]
            if store_type not in Magnit.OFFLINE_TYPES.values():
                return {'reason':'catalog_check_failed'}
            for term in dict.fromkeys(filter(None, (detail.brand, saved.name))):
                key = (saved.store.id, store_type, term)
                pending = searches.get(key)
                if pending is None:
                    pending = searches[key] = asyncio.create_task(listing(*key))
                rows = await pending
                if saved.id in rows:
                    return check_magnit(saved, detail, rows[saved.id], store_type, item['quantity'])
            return {'reason':'catalog_not_reproduced'}
        except (httpx.HTTPError, BudgetExceeded, TimeoutError, ValueError, TypeError, KeyError, RuntimeError):
            return {'reason':'catalog_check_failed'}

    if not items:
        return {}
    tasks = {item['id']:asyncio.create_task(check(item)) for item in items}
    try:
        _, pending = await asyncio.wait(tasks.values(), timeout=25)
        return {key:({'reason':'catalog_check_failed'} if task in pending else task.result())
                for key, task in tasks.items()}
    finally:
        pending = [task for task in (*tasks.values(), *searches.values()) if not task.done()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def route_current(data, route):
    if data.get('route_stale') or not route or route.get('list_version') != data['version']:
        return False
    if any(key not in route for key in ('purchase_mode','discounts_only','calculated_at')):
        return False
    rows = {item['id']:item for item in data['items']}
    clock = datetime.now(timezone.utc)
    for plan in route['plans']:
        for stop in plan['stops']:
            for saved in stop['items']:
                current = rows.get(saved['id'])
                if not current or not current.get('selected',True) or current.get('purchased') or current['quantity'] != saved['quantity']:
                    return False
                if (current.get('route_access') or {}).get('status')=='restricted':
                    return False
                if item_issue(current, route['purchase_mode'],discounts_only=route['discounts_only']):
                    return False
                current_offer, saved_offer = current['offer'], saved['offer']
                if any(value != saved_offer.get(key) for key,value in current_offer.items() if key != 'store'):
                    return False
                current_store, saved_store = current_offer['store'], saved_offer['store']
                if any(value != saved_store.get(key) for key,value in current_store.items() if key != 'opening_hours'):
                    return False
                if saved['offer']['source'] == 'magnit' and route['purchase_mode'] == 'in_store':
                    proof = (saved.get('route_validation') or {}).get('checked_at')
                    if not fresh_observation(proof, as_of=clock):
                        return False
    return True
