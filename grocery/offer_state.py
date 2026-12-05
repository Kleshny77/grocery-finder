"""Shared interpretation of an observation; a failed read never means sold out."""
from datetime import datetime, timezone
from math import isfinite
from .discounts import checkout_prices


PRICE_MAX_AGE_SECONDS = 24 * 60 * 60
STOCK_MAX_AGE_SECONDS = 5 * 60
READ_FAILURES = {
    'sku_not_in_results':'Артикул не найден в прочитанной выдаче филиала',
    'product_page_missing':'Карточка товара вернула 404',
    'network_blocked':'Магазин отклонил запрос каталога',
}
FAILED_CHECKS = READ_FAILURES.keys() | {
    'unconfirmed','error','unread','budget_exhausted','not_checked_budget','context_changed',
    'identity_changed','not_supported','needs_login','disabled','invalid_saved_offer',
}


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def price_refresh_due_at(offer):
    observed = timestamp(offer.get('observed_at'))
    if observed is None:
        return None
    promotion = offer.get('quantity_promotion')
    bundle_expiry = promotion.get('valid_until') if isinstance(promotion,dict) else None
    deadlines = [observed+PRICE_MAX_AGE_SECONDS]
    for value in (offer.get('price_valid_until'),bundle_expiry):
        if value is not None:
            expiry = timestamp(value)
            deadlines.append(expiry if expiry is not None else observed)
    return min(deadlines)


def evidence_age(stamp, *, as_of=None):
    try:
        measured = datetime.fromisoformat(stamp.replace('Z','+00:00'))
        return ((as_of or datetime.now(timezone.utc))-measured).total_seconds()
    except (AttributeError, TypeError, ValueError):
        return None


def fresh_observation(stamp, *, max_age=300, as_of=None, cached=False):
    age = evidence_age(stamp, as_of=as_of)
    return age is not None and 0 <= age <= max_age and not cached


def availability_observation(offer, check_status='not_checked', *, as_of=None, max_age=STOCK_MAX_AGE_SECONDS):
    scope = ((offer.get('store_context_verified') and (offer.get('store') or {}).get('id'))
             or (offer.get('delivery_address_verified') and offer.get('delivery_verified_address'))
             or (offer.get('catalog_context_verified') and offer.get('catalog_verified_address')))
    quantity = offer.get('stock')
    quantity_valid = type(quantity) in {int,float} and isfinite(quantity) and quantity >= 0
    if offer.get('availability') == 'unavailable' or (quantity_valid and quantity == 0):
        reported = 'unavailable'
    elif offer.get('availability') == 'confirmed' or (quantity_valid and quantity > 0):
        reported = 'available'
    else:
        reported = 'unknown'
    if not scope or reported == 'unknown':
        return {'state':'unknown','observed_at':None,'evidence':None}
    stamp = offer.get('stock_observed_at') or offer.get('observed_at')
    fresh = check_status not in FAILED_CHECKS and fresh_observation(
        stamp, as_of=as_of, max_age=max_age, cached=offer.get('cache_hit',False))
    return {'state':reported if fresh else 'unknown','observed_at':stamp,
            'evidence':offer.get('stock_evidence') or 'scoped_catalog_response','reported_state':reported}


def observation(offer, check_status='not_checked', attempted_at=None, max_age=300, *, as_of=None, stock=None):
    o=offer or {}
    age=evidence_age(o.get('observed_at'), as_of=as_of)
    fresh=age is not None and 0<=age<=max_age and not o.get('cache_hit',False)
    price=o.get('price_rub')
    payable=type(price) in {int,float} and isfinite(price) and price>0 and not o.get('price_is_reference_only')
    if o.get('price_valid_until') is not None:
        expiry = timestamp(o['price_valid_until'])
        payable = payable and expiry is not None and (as_of or datetime.now(timezone.utc)).timestamp()<expiry
    failed=check_status in FAILED_CHECKS
    if stock is not None or o.get('stock_observed_at'):
        if stock is None:
            stock=availability_observation(o,check_status,as_of=as_of)
        explicit_absence=stock['state']=='unavailable'
    else:
        # Older offers use a single timestamp for price and availability.
        stock=availability_observation(o,check_status,as_of=as_of)
        explicit_absence=bool(o and (o.get('availability')=='unavailable' or o.get('stock')==0))
    price_observation_fresh=fresh and payable and not failed and check_status!='availability_only'
    if failed:state='unread'
    elif check_status in {'not_checked','not_requested'} and not o:state='not_checked'
    elif not fresh:state='stale' if o else 'not_checked'
    elif explicit_absence:state='unavailable'
    elif o.get('price_valid_until') is not None and not payable:state='stale'
    elif not payable or not checkout_prices(o, 1, at=as_of)['best_discount_percent']:state='no_discount'
    else:state='fresh'
    labels={'fresh':'Свежая цена каталога со скидкой','no_discount':'Свежая цена каталога; скидка не указана','stale':'Старое наблюдение',
            'unread':'Не удалось прочитать; наличие неизвестно','unavailable':'Каталог явно сообщает об отсутствии','not_checked':'Ещё не проверялось'}
    return {'state':state,'label':READ_FAILURES.get(check_status, labels[state]),
            'price_observation_fresh':price_observation_fresh,
            'price_fresh':price_observation_fresh and not explicit_absence,'availability_observation':stock,
            'price_observed_at':o.get('observed_at'),'attempted_at':attempted_at,
            'age_seconds':int(age) if age is not None and age>=0 else None,
            'discount_confirmed':state=='fresh','physical_stock_guaranteed':False}
