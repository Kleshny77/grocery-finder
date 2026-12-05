"""Conservative product identity shared by review history and discovery."""
import json
import re
from .models import Offer
from .market import identity,canonical_text


def listing_sku(offer):
    # A row identifier is local to the feed unless the source declares a SKU.
    gtin = offer.gtin if offer.gtin_verified else None
    variant = (tuple(re.findall(r'[a-zа-я0-9]+(?:\.[0-9]+)?|%', canonical_text(offer.name))),
               offer.amount, offer.amount_unit, offer.price_basis, offer.package_revision, gtin)
    if offer.catalog_product_id:
        return ('retailer_sku', offer.source, offer.catalog_product_id, *variant)
    return ('channel_sku', offer.source, offer.sales_channel, offer.id, *variant)


def offer_identity(value):
    """Product family, trade item, retailer SKU and buying context are distinct."""
    offer = value if isinstance(value, Offer) else Offer.model_validate(value)
    sku = listing_sku(offer)
    package = identity(offer)
    context = (offer.source, offer.sales_channel, offer.id,
               offer.store.id if offer.store else None,
               offer.catalog_verified_address or offer.delivery_verified_address)
    return {'product': identity(offer, ignore_size=True), 'package': package, 'retailer_sku': sku,
            'listing': (*context, sku)}


def product_keys(value):
    offer = value if isinstance(value, Offer) else Offer.model_validate(value)
    identities = offer_identity(offer)
    keys = [identities['retailer_sku'], identities['package']]
    if offer.catalog_product_id == offer.id:
        # Older records may only have the identifier in the channel-local field.
        keys.append(listing_sku(offer.model_copy(update={'catalog_product_id': None})))
    return [json.dumps(key, ensure_ascii=False, separators=(',', ':')) for key in keys if key is not None]


def same_product(first,second):
    return bool(set(product_keys(first)).intersection(product_keys(second)))


def excluded_by_review(offer,rows):
    for row in rows:
        if row.get('disposition')!='archive':continue
        # A bad deal or today's walk is not a permanent rejection of the product.
        if row.get('archive_reason') in {'bad_offer','not_today','bought'}:continue
        if same_product(offer,row['original']):return True
    return False
