"""Classify the price channel before comparing offers for a walking trip."""
from typing import Literal

from .preferences import EXCLUDED_SALES_CHANNELS, EXCLUDED_SOURCES

PurchaseMode = Literal['in_store', 'store_or_pickup']

IN_STORE_CHANNELS = {
    'magnit': {'magnit_in_store'},
    'pyaterochka': {'direct'},
    'dixy': {'direct', 'dixy_web_store'},
    'auchan': {'auchan_store_scanner'},
    'vkusvill': {'vkusvill_base_basket'},
    'krasnoe_beloe': {'direct'},
    'yarche': {'direct'},
    'bristol': {'direct'},
}


def purchase_channel(offer):
    source, channel = offer['source'], offer.get('sales_channel')
    if source in EXCLUDED_SOURCES or channel in EXCLUDED_SALES_CHANNELS:
        return 'excluded'
    if offer.get('fulfillment') != 'pickup':
        return 'delivery' if offer.get('fulfillment') in {'delivery', 'delivery_candidate'} else 'unknown'
    store = offer.get('store') or {}
    if not offer.get('store_context_verified') or not store.get('id') or not store.get('address'):
        return 'unknown'
    if channel in IN_STORE_CHANNELS.get(source, ()):
        return 'in_store'
    if source in {'magnolia', 'lenta'} or 'pickup' in (channel or '') or 'preorder' in (channel or ''):
        return 'online_pickup'
    if channel in {'edadeal', 'fasol_promotions'}:
        return 'published'
    return 'unknown'


def purchase_mode_issue(offer, mode):
    channel = purchase_channel(offer)
    if mode == 'in_store' and channel != 'in_store':
        return 'in_store_price_required'
    if channel == 'excluded':
        return 'excluded_channel'
    return None
