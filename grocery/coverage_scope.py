"""Classify price evidence by what its retailer or publisher actually supplied."""

from .offer_state import timestamp
from .preferences import EXCLUDED_SALES_CHANNELS

PROMOTION_CHANNELS = {'edadeal', 'fasol_promotions'}
PROMOTION_METHODS = {'official_district_membership_promotions', 'retailer_branch_promotion_feed'}
PROMOTION_SCOPES = {'published_promotions', 'published_offers', 'published_district_promotions'}
BRANCH_CHANNELS = {'magnit_in_store', 'dixy_web_store'}
BRANCH_METHODS = {
    'dixy_http_address_card', 'native_store_directory_and_product_address', 'native_store_listing',
    'globus_guest_store_readback', 'store_card_and_native_store_headers', 'winelab_pos_code_and_address_readback',
}
# The recorded direct offer is already required to have verified store context.
# Only adapters known to return a catalogue for the branch qualify here.
DIRECT_BRANCH_SOURCES = {'pyaterochka', 'perekrestok', 'dixy', 'bristol', 'krasnoe_beloe', 'amwine', 'winelab', 'globus'}
PICKUP_CHANNELS = {'lenta_online_pickup', 'dobryninsky_online_pickup', 'palych_pickup_preorder'}


def price_scope(source, channel=None, method=None, declared_scope=None):
    channel, method, declared_scope = (item if isinstance(item,str) else None
                                       for item in (channel,method,declared_scope))
    if (channel in PROMOTION_CHANNELS or method in PROMOTION_METHODS or declared_scope in PROMOTION_SCOPES
            or source == 'magnit' and declared_scope == 'native_catalog_pages'):
        return 'promotions'
    if (method == 'retailer_uniform_price_policy_and_product_store_stock'
            or channel == 'vkusvill_base_basket' or declared_scope == 'uniform_price_policy_subset'):
        return 'limited_program'
    if channel == 'auchan_store_scanner' or method == 'native_offline_scanner_ean_merchant':
        return 'store_scanner'
    if (channel in PICKUP_CHANNELS or source == 'magnolia' and channel == 'direct'
            or method in {'lenta_exact_item_store_readback', 'native_pickup_zone_address_coordinates_readback'}):
        return 'online_pickup'
    if (channel in BRANCH_CHANNELS or method in BRANCH_METHODS
            or channel == 'direct' and source in DIRECT_BRANCH_SOURCES):
        return 'branch_catalog'
    return 'unknown'


def direct_price_sample(entry, *, now):
    """Read both current and legacy observations without promoting an unknown channel."""
    candidates = []
    for field in ('last_direct_price_example', 'last_price_example'):
        value = entry.get(field)
        if not isinstance(value, dict):
            continue
        channel = value.get('sales_channel')
        price = value.get('price_rub')
        name = value.get('name')
        stamp = timestamp(value.get('observed_at'))
        if (not isinstance(channel,str) or not channel or channel in EXCLUDED_SALES_CHANNELS or value.get('cache_hit')
                or value.get('price_audience') == 'personal' or value.get('price_is_reference_only') is not False
                or type(price) not in (int,float) or not 0 < price < float('inf')
                or not value.get('id') or not isinstance(name,str) or not name.strip() or stamp is None or stamp > now):
            continue
        if price_scope(entry.get('source'),channel,value.get('price_context_method'),
                       value.get('scope') or value.get('catalog_scope'))=='branch_catalog':
            candidates.append((stamp,value))
    return max(candidates,key=lambda item:item[0],default=(None,None))[1]
