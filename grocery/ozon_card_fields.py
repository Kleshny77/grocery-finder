"""Persist already verified public fields from one addressed Fresh read."""

import math
import re
from urllib.parse import urlsplit

from .catalog_fields import catalog_field_coverage
from .normalize import amount_from_name, assorted_product, clean
from .product_media import image_url
from .ranking import normalized_address


SOURCE = 'ozon_fresh'
SCOPE = 'delivery_search'
CHANNEL = 'delivery_catalog'
SKU = re.compile(r'[0-9]{6,20}')
WINDOW_KEYS = ('source', 'query', 'page', 'detail_offset', 'next_page', 'next_detail_offset',
               'catalog_path', 'product_ids', 'processed_product_ids')
PRICE_FIELDS = {'id', 'catalog_product_id', 'source', 'name', 'url', 'price_rub', 'regular_price_rub',
                'bank_price_rub', 'bank_price_condition', 'requires_loyalty', 'observed_at',
                'price_basis', 'amount', 'amount_unit', 'unit_price', 'unit_price_unit', 'fulfillment',
                'catalog_context_verified', 'catalog_verified_address', 'evidence_urls'}


def exact_address(value):
    address = normalized_address(value) if isinstance(value, str) else ''
    return address if any(c.isalpha() for c in address) and any(c.isdigit() for c in address) else ''


def fresh_product_url(value, sku):
    if not isinstance(value, str):
        return False
    try:
        page = urlsplit(value)
    except ValueError:
        return False
    return (page.scheme == 'https' and page.netloc in {'www.ozon.ru', 'ozon.ru'} and not page.fragment
            and page.path == f'/product/{sku}/' and page.query == 'miniapp=supermarket')


def delivery_window(request, state, result, observed_at):
    from .catalog_progress import card_observed_time

    if (result is None or result.source != SOURCE or result.read_method != 'native_browser'
            or result.cache_hit or result.status not in {'ok', 'partial'}):
        return None
    evidence = result.browser_evidence
    address = exact_address(state.get('selected_address'))
    packets = evidence.get('pagination')
    if (evidence.get('scope') != SCOPE or not address or address != exact_address(request.location.address)
            or address != exact_address(evidence.get('selected_address'))
            or not isinstance(packets, list) or not any(isinstance(packet, dict)
                and exact_address(packet.get('selected_address')) == address
                and all(packet.get(key) == state.get(key) for key in WINDOW_KEYS) for packet in packets)):
        return None
    processed = state.get('processed_product_ids')
    product_ids = state.get('product_ids')
    offset = state.get('detail_offset', 0)
    if (not isinstance(processed, list) or not isinstance(product_ids, list) or type(offset) is not int
            or offset < 0 or processed != product_ids[offset:offset+len(processed)]
            or any(not isinstance(sku, str) or not SKU.fullmatch(sku) for sku in processed)
            or len(set(processed)) != len(processed)):
        return None
    started = card_observed_time(result.observed_at)
    if (started is None or type(observed_at) not in (int, float) or not math.isfinite(observed_at)
            or not 0 <= observed_at-started <= 300):
        return None
    return address, set(processed), started


def delivery_cards(result, address, skus, started, observed_at):
    from .catalog_progress import amwine_nutrition_record, card_observed_time

    declared = result.browser_evidence.get('ozon_card_fields')
    if not isinstance(declared, dict):
        return {}
    cards = {}
    for sku in skus & declared.keys():
        card = declared[sku]
        if not isinstance(card, dict) or card.get('sku') != sku:
            continue
        url, stamp = card.get('url'), card.get('observed_at')
        title = card.get('name')
        checked = card_observed_time(stamp)
        if (checked is None or not started <= checked <= observed_at
                or exact_address(card.get('selected_address')) != address or not fresh_product_url(url, sku)
                or not isinstance(title, str) or not (name := clean(title)) or assorted_product(name)):
            continue
        urls = card.get('photo_candidates')
        images = list(dict.fromkeys(image for value in urls if (image := image_url(SOURCE, value))))[:10] \
            if isinstance(urls, list) else []
        cards[sku] = {'sku':sku, 'name':name, 'url':url, 'observed_at':stamp, 'photo_candidates':images,
                      **amwine_nutrition_record(card.get('nutrition'), url, stamp)}
    return cards


def delivery_prices(result, cards, address):
    from .catalog_progress import card_observed_time

    prices, accepted, conflicts = {}, {}, set()
    for offer in (*result.offers, *result.catalog_price_evidence):
        sku = offer.id
        card = cards.get(sku)
        if (not card or offer.catalog_product_id != sku or offer.source != SOURCE or offer.sales_channel != 'direct'
                or offer.fulfillment != 'delivery_candidate' or not offer.catalog_context_verified
                or exact_address(offer.catalog_verified_address) != address or offer.cache_hit
                or offer.price_is_reference_only or offer.price_audience != 'public'
                or not math.isfinite(offer.price_rub) or offer.price_rub <= 0 or offer.price_basis != 'package'
                or offer.url != card['url'] or clean(offer.name).casefold() != card['name'].casefold()
                or card_observed_time(offer.observed_at) != card_observed_time(card['observed_at'])
                or (offer.amount, offer.amount_unit) != amount_from_name(card['name'])
                or offer.requires_loyalty and (
                    offer.bank_price_rub != offer.price_rub or not offer.bank_price_condition)):
            continue
        price = offer.model_dump(include=PRICE_FIELDS, mode='json', exclude_none=True)
        price['sales_channel'] = CHANNEL
        if sku in prices and prices[sku] != price:
            conflicts.add(sku)
        prices[sku] = price
        accepted.setdefault(sku, set()).add(id(offer))
    return ({sku:price for sku, price in prices.items() if sku not in conflicts},
            {key for sku, keys in accepted.items() if sku not in conflicts for key in keys})


def delivery_batch(request, state, result, observed_at):
    window = delivery_window(request, state, result, observed_at)
    if window is None:
        return {}, {}, set()
    address, skus, started = window
    cards = delivery_cards(result, address, skus, started, observed_at)
    prices, accepted = delivery_prices(result, cards, address)
    return cards, prices, accepted


def delivery_field_summary(row):
    from .deep_catalog import kbju_complete

    skus = set(row['ids'])
    cards = {sku:card for sku, card in row.get('sku_card_observations', {}).items() if sku in skus}
    complete = {sku:card['nutrition']['basis'] for sku, card in cards.items()
                if kbju_complete(card.get('nutrition'))}
    gallery = {sku:card['photo_candidates'] for sku, card in cards.items() if card.get('photo_candidates')}
    fields = catalog_field_coverage(skus, price=row.get('sku_prices'), exact_name=cards, nutrition=complete)
    fields['published_photo_links'] = {'confirmed':len(gallery), 'total':len(skus)}
    return {'catalog_field_coverage':fields,
            'ozon_card_observations':{'exact_cards':len(cards), 'with_complete_nutrition':len(complete),
                'nutrition_partial':sum(card.get('nutrition_status') == 'partial' for card in cards.values()),
                'with_photo_candidate':len(gallery), 'photo_candidates':sum(map(len, gallery.values())),
                'catalog_availability_unknown':len(skus), 'physical_stock_verified':False}}
