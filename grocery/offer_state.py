"""Shared interpretation of an observation; a failed read never means sold out."""
from datetime import datetime, timezone
from math import isfinite
from .discounts import checkout_prices


def evidence_age(stamp, *, as_of=None):
    try:
        measured = datetime.fromisoformat(stamp.replace('Z','+00:00'))
        return ((as_of or datetime.now(timezone.utc))-measured).total_seconds()
    except (AttributeError, TypeError, ValueError):
        return None


def fresh_observation(stamp, *, max_age=300, as_of=None, cached=False):
    age = evidence_age(stamp, as_of=as_of)
    return age is not None and 0 <= age <= max_age and not cached


def observation(offer, check_status='not_checked', attempted_at=None, max_age=300, *, as_of=None):
    o=offer or {}
    age=evidence_age(o.get('observed_at'), as_of=as_of)
    fresh=age is not None and 0<=age<=max_age and not o.get('cache_hit',False)
    price=o.get('price_rub')
    payable=type(price) in {int,float} and isfinite(price) and price>0 and not o.get('price_is_reference_only')
    read_failures={
        'sku_not_in_results':'Артикул не найден в прочитанной выдаче филиала',
        'product_page_missing':'Карточка товара вернула 404',
        'network_blocked':'Магазин отклонил запрос каталога',
    }
    failed=(check_status in read_failures or check_status in {
        'unconfirmed','error','unread','budget_exhausted','not_checked_budget','context_changed',
        'identity_changed','not_supported','needs_login','disabled','invalid_saved_offer',
    })
    explicit_absence=bool(o and (o.get('availability')=='unavailable' or o.get('stock')==0))
    if failed:state='unread'
    elif check_status in {'not_checked','not_requested'} and not o:state='not_checked'
    elif not fresh:state='stale' if o else 'not_checked'
    elif explicit_absence:state='unavailable'
    elif not payable or not checkout_prices(o, 1, at=as_of)['best_discount_percent']:state='no_discount'
    else:state='fresh'
    labels={'fresh':'Свежая цена каталога со скидкой','no_discount':'Свежая цена каталога; скидка не указана','stale':'Старое наблюдение',
            'unread':'Не удалось прочитать; наличие неизвестно','unavailable':'Каталог явно сообщает об отсутствии','not_checked':'Ещё не проверялось'}
    return {'state':state,'label':read_failures.get(check_status, labels[state]),
            'price_fresh':fresh and payable and not failed and not explicit_absence,
            'price_observed_at':o.get('observed_at'),'attempted_at':attempted_at,
            'age_seconds':int(age) if age is not None and age>=0 else None,
            'discount_confirmed':state=='fresh','physical_stock_guaranteed':False}
