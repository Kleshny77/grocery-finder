"""Published ranges from K&B's addressed mobile catalogue."""
from math import isfinite

from .normalize import amount_from_name, assorted_product, clean


SCOPE = 'kb_selected_store_published_availability'
EVIDENCE = 'kb_where_buy_published_range'
PUBLISHED_RANGES = {
    'Не более 3 шт': ('limited', 1, 3),
    'От 4 до 10 шт': ('in_stock', 4, 10),
    'Больше 10 шт': ('in_stock', 11, None),
}


def product_variant(product):
    amount, unit = amount_from_name(product.get('measure'))
    return clean(product.get('name')), amount, unit


def published_availability(row, product, store, mobile_id, stamp):
    """Call only after confirming the product and uniquely matching its shop row."""
    name, amount, unit = product_variant(product)
    if not name or amount is None or not isfinite(amount) or amount <= 0 or assorted_product(name):
        return None
    label = clean(row.get('desc_quantity')).rstrip('.')
    bounds = PUBLISHED_RANGES.get(label)
    available, quantity = row.get('available_shop'), row.get('quantity')
    card = {
        'sku': product['product_id'], 'store_id': store.id, 'store_address': store.address,
        'mobile_shop_id': mobile_id, 'scope': SCOPE, 'evidence': EVIDENCE,
        'name': name, 'package_amount': amount, 'package_unit': unit,
        'observed_at': stamp, 'published_availability': 'unknown', 'nutrition_status': 'not_read',
        'physical_stock_verified': False,
    }
    if bounds is None or type(available) is not bool or type(quantity) is not int:
        return {**card, 'availability_reason': 'availability_signals_missing'}
    state, minimum, maximum = bounds
    if not available or quantity < minimum or maximum is not None and quantity > maximum:
        return {**card, 'availability_reason': 'availability_signals_conflict'}
    return {**card, 'published_availability': state, 'published_quantity_range': label}


def matching_availability(card, sku, store_id, address, variant, *, mobile_shop_id=None):
    from .ranking import normalized_address

    if (not isinstance(card, dict) or not isinstance(store_id, str) or not sku or card.get('sku') != sku
            or card.get('store_id') != store_id or not normalized_address(address)
            or normalized_address(card.get('store_address')) != normalized_address(address)
            or card.get('scope') != SCOPE or card.get('evidence') != EVIDENCE
            or (card.get('name'), card.get('package_amount'), card.get('package_unit')) != variant
            or card.get('physical_stock_verified') is not False):
        return False
    code = card.get('mobile_shop_id')
    if (not isinstance(code, str) or not code.isascii() or not code.isdecimal()
            or mobile_shop_id is not None and code != mobile_shop_id
            or store_id.startswith('mobile:') and store_id != 'mobile:'+code):
        return False
    state, label = card.get('published_availability'), card.get('published_quantity_range')
    if state == 'unknown':
        return label is None and card.get('availability_reason') in (
            'availability_signals_missing', 'availability_signals_conflict')
    return isinstance(label, str) and label in PUBLISHED_RANGES and state == PUBLISHED_RANGES[label][0]
