"""Shared interpretation of an observation; a failed read never means sold out."""
from datetime import datetime, timezone
from math import isfinite
from .discounts import checkout_prices
from .globus_availability import EVIDENCE, ORDER_UNAVAILABLE, SCOPE, matching_storefront_status


PRICE_MAX_AGE_SECONDS = 24 * 60 * 60
STOCK_MAX_AGE_SECONDS = 5 * 60
DIXY_SITE_PURCHASE_SCOPE = 'selected_store_site_purchase'
DIXY_SITE_PURCHASE_EVIDENCE = 'dixy_address_card_can_buy'


def price_refresh_due_at(offer):
    def timestamp(value):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    observed = timestamp(offer.get('observed_at'))
    if observed is None:
        return None
    deadlines = [observed+PRICE_MAX_AGE_SECONDS]
    promotion = offer.get('quantity_promotion')
    promotion_validity = promotion.get('valid_until') if isinstance(promotion,dict) else None
    for validity in (offer.get('price_valid_until'),promotion_validity):
        if validity is not None:
            expiry = timestamp(validity)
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


READ_FAILURES = {
    'sku_not_in_results':'Артикул не найден в прочитанной выдаче филиала',
    'product_page_missing':'Карточка товара вернула 404',
    'network_blocked':'Магазин отклонил запрос каталога',
}
FAILED_CHECKS = READ_FAILURES.keys() | {
    'unconfirmed','error','unread','budget_exhausted','not_checked_budget','context_changed',
    'identity_changed','not_supported','needs_login','disabled','invalid_saved_offer',
}


def catalog_availability_observation(offer, check_status='not_checked', *, as_of=None, max_age=300):
    store = (offer.get('store') or {}).get('id')
    if not offer.get('store_context_verified') or not store:
        return None
    sku = offer.get('catalog_product_id') or offer.get('id')
    value = (offer.get('metrics') or {}).get('catalog_availability')
    if offer.get('source') == 'lenta' and offer.get('sales_channel') == 'lenta_online_pickup':
        return lenta_pickup_observation(offer,value,sku,store,check_status,as_of,max_age)
    if offer.get('source') == 'dixy' and offer.get('sales_channel') in {'direct','dixy_web_store'}:
        return dixy_site_purchase_observation(offer,value,sku,store,check_status,as_of,max_age)
    if offer.get('source') == 'krasnoe_beloe' and offer.get('sales_channel') == 'direct':
        return kb_catalog_observation(offer,value,sku,store,check_status,as_of,max_age)
    if offer.get('source') != 'globus' or offer.get('sales_channel') != 'direct':
        return None
    state = matching_storefront_status(value, sku=sku, store_id=store)
    if not state:
        return None
    stamp = value['observed_at']
    fresh = check_status not in FAILED_CHECKS and fresh_observation(
        stamp, as_of=as_of, max_age=max_age, cached=offer.get('cache_hit', False))
    labels = {'available': 'Доступен в онлайн-витрине филиала',
              'temporarily_unavailable': 'Временно недоступен в онлайн-витрине филиала',
              'unavailable': 'Недоступен в онлайн-витрине филиала'}
    return {'state': state, 'scope': SCOPE, 'evidence': EVIDENCE, 'state_id': value['state_id'],
            'sku': sku, 'store_id': store, 'observed_at': stamp, 'fresh': fresh,
            'label': labels[state] if fresh else 'Прошлая проверка онлайн-витрины: ' + labels[state].lower(),
            'physical_stock_verified': False}


def kb_catalog_observation(offer, value, sku, store, check_status, as_of, max_age):
    from .kb_availability import matching_availability

    if (offer.get('store_context_verified') is not True or offer.get('fulfillment') != 'pickup'
            or offer.get('id') != f'{store}:mobile:{sku}'
            or not matching_availability(value, sku, store, offer['store'].get('address'),
                                         (offer.get('name'), offer.get('amount'), offer.get('amount_unit')))):
        return None
    stamp = value.get('observed_at')
    age = evidence_age(stamp, as_of=as_of)
    if age is None or age < 0:
        return None
    fresh = check_status not in FAILED_CHECKS and age <= max_age and not offer.get('cache_hit', False)
    if quantity_range := value.get('published_quantity_range'):
        state = 'available'
        label = 'Приложение К&Б для этого филиала показывает «' + quantity_range + '»'
    else:
        state = 'unknown'
        label = ('Приложение К&Б вернуло противоречивые данные о наличии'
                 if value['availability_reason'] == 'availability_signals_conflict'
                 else 'Наличие в приложении К&Б неизвестно')
    return {**value, 'state':state, 'fresh':fresh, 'label':label if fresh else 'Прошлая проверка: '+label.lower()}


def lenta_pickup_observation(offer, value, sku, store, check_status, as_of, max_age):
    from .lenta import PICKUP_AVAILABILITY_EVIDENCE

    labels = {'available':'Доступен для онлайн-самовывоза в этом филиале',
              'unavailable':'Недоступен для онлайн-самовывоза в этом филиале'}
    if (not isinstance(value,dict) or offer.get('fulfillment') != 'pickup'
            or not sku or offer.get('catalog_product_id') != offer.get('id')
            or value.get('sku') != sku or value.get('store_id') != store
            or value.get('scope') != 'selected_store_online_pickup'
            or value.get('evidence') != PICKUP_AVAILABILITY_EVIDENCE
            or value.get('physical_stock_verified') is not False):
        return None
    state = value.get('state')
    stamp = value.get('observed_at')
    age = evidence_age(stamp,as_of=as_of)
    if state not in ('available','unavailable') or age is None or age < 0:
        return None
    fresh = check_status not in FAILED_CHECKS and age <= max_age
    return {**value, 'fresh':fresh,
            'label':labels[state] if fresh else 'Прошлая проверка самовывоза: ' + labels[state].lower()}


def dixy_site_purchase_observation(offer, value, sku, store, check_status, as_of, max_age):
    from .dixy import article_code, linked_article, same_address

    address = (offer.get('store') or {}).get('address')
    if (offer.get('store_context_verified') is not True or offer.get('fulfillment') != 'pickup'
            or not sku or sku != offer.get('id') or not address
            or offer.get('price_context_method') not in {'dixy_http_address_card', 'native_store_directory_and_product_address'}
            or not (article := linked_article(offer))):
        return None
    read = (offer.get('metrics') or {}).get('catalog_read') or {}
    if not isinstance(read,dict) or (read.get('network_index_article') and article_code(read['network_index_article']) != article):
        return None

    if value is None:
        # Older offers recorded the boolean with the price from the same addressed card.
        can_buy = read.get('website_buyable')
        stamp = offer.get('observed_at')
    else:
        if (not isinstance(value,dict) or value.get('scope') != DIXY_SITE_PURCHASE_SCOPE
                or value.get('evidence') != DIXY_SITE_PURCHASE_EVIDENCE or value.get('sku') != sku
                or value.get('store_id') != store or value.get('article') != article
                or not same_address(value.get('store_address'),address)
                or value.get('physical_stock_verified') is not False):
            return None
        can_buy = value.get('can_buy')
        stamp = value.get('observed_at')
    age = evidence_age(stamp,as_of=as_of)
    if type(can_buy) is not bool or age is None or age < 0:
        return None
    fresh = check_status not in FAILED_CHECKS and age <= max_age and not offer.get('cache_hit',False)
    label = ('Сайт филиала показывает возможность покупки' if can_buy
             else 'Сайт филиала показывает, что покупка недоступна')
    return {'state': 'buyable' if can_buy else 'not_buyable', 'scope': DIXY_SITE_PURCHASE_SCOPE,
            'evidence': DIXY_SITE_PURCHASE_EVIDENCE, 'can_buy': can_buy, 'article': article,
            'sku': sku, 'store_id': store, 'store_address': address, 'observed_at': stamp, 'fresh': fresh,
            'label': label if fresh else 'Прошлая проверка сайта: ' + label.lower(),
            'physical_stock_verified': False}


def catalog_order_unavailable(status):
    return bool(status and status['fresh'] and status['state'] in ORDER_UNAVAILABLE)


def availability_observation(offer, check_status='not_checked', *, as_of=None, max_age=STOCK_MAX_AGE_SECONDS):
    state = offer.get('availability', 'unknown')
    quantity = offer.get('stock')
    if offer.get('source') == 'globus' and quantity is None and not offer.get('stock_evidence'):
        # Older Globus snapshots promoted a storefront flag into the general stock state.
        state = 'unknown'
    valid_quantity = type(quantity) in {int, float} and isfinite(quantity) and quantity >= 0
    scoped = bool(
        (offer.get('store_context_verified') and (offer.get('store') or {}).get('id'))
        or (offer.get('delivery_address_verified') and offer.get('delivery_verified_address'))
        or (offer.get('catalog_context_verified') and offer.get('catalog_verified_address'))
    )
    if state == 'unavailable' or (valid_quantity and quantity == 0):
        reported = 'unavailable'
    elif state == 'confirmed' or (valid_quantity and quantity > 0):
        reported = 'available'
    else:
        reported = 'unknown'
    if not scoped or reported == 'unknown':
        return {'state':'unknown', 'observed_at':None, 'evidence':None}
    stamp = offer.get('stock_observed_at') or offer.get('observed_at')
    current = check_status not in FAILED_CHECKS and fresh_observation(
        stamp, as_of=as_of, max_age=max_age, cached=offer.get('cache_hit', False))
    return {'state':reported if current else 'unknown', 'observed_at':stamp,
            'evidence':offer.get('stock_evidence') or 'scoped_catalog_response',
            'reported_state':reported}


def observation(offer, check_status='not_checked', attempted_at=None, max_age=300, *, as_of=None, stock=None):
    o=offer or {}
    age=evidence_age(o.get('observed_at'), as_of=as_of)
    fresh=age is not None and 0<=age<=max_age and not o.get('cache_hit',False)
    price=o.get('price_rub')
    valid_price=type(price) in {int,float} and isfinite(price) and price>0
    quote=checkout_prices(o, 1, at=as_of) if valid_price else None
    payable=bool(quote and quote['best_unit_rub'] is not None)
    failed=check_status in FAILED_CHECKS
    if stock is None:
        stock=availability_observation(o, check_status, as_of=as_of, max_age=max_age)
    explicit_absence=stock['state']=='unavailable'
    if failed:state='unread'
    elif check_status in {'not_checked','not_requested'} and not o:state='not_checked'
    elif explicit_absence:state='unavailable'
    elif not fresh:state='stale' if o else 'not_checked'
    elif not payable:state='price_unconfirmed'
    elif not quote['best_discount_percent']:state='no_discount'
    else:state='fresh'
    labels={'fresh':'Свежая цена каталога со скидкой','no_discount':'Свежая цена каталога; скидка не указана','stale':'Старое наблюдение',
            'price_unconfirmed':'Действующая цена не подтверждена','unread':'Не удалось прочитать; наличие неизвестно','unavailable':'Каталог явно сообщает об отсутствии','not_checked':'Ещё не проверялось'}
    price_observation_fresh = fresh and payable and not failed
    result = {'state':state,'label':READ_FAILURES.get(check_status, labels[state]),
            'price_observation_fresh':price_observation_fresh,
            'price_fresh':price_observation_fresh and not explicit_absence,
            'availability_observation':stock,'price_observed_at':o.get('observed_at'),'attempted_at':attempted_at,
            'age_seconds':int(age) if age is not None and age>=0 else None,
            'discount_confirmed':state=='fresh','physical_stock_guaranteed':False}
    if failed and stock['state']!='unknown' and check_status not in READ_FAILURES:
        result['label'] = 'Цену не удалось подтвердить'
    if catalog := catalog_availability_observation(o, check_status, as_of=as_of, max_age=max_age):
        result['catalog_availability'] = catalog
    return result
