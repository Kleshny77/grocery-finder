"""Scoped price reductions and separately disclosed multi-buy conditions."""
from itertools import islice
from decimal import Decimal
from datetime import datetime, timezone

from .normalize import clean, finalize_offer


def checkout_prices(offer, quantity, *, allow_loyalty=True, at=None):
    """Keep the one-package price, the advertised option and the basket distinct."""
    promotion = offer.get('quantity_promotion')
    minimum = offer.get('applied_min_quantity')
    price = offer['price_rub']
    regular = offer.get('regular_price_rub')
    single = price if not minimum else None
    conditional = None
    if minimum:
        # Older ranked offers stored the one-pack price as regular_price_rub.
        if (promotion and promotion['minimum_quantity'] == minimum and promotion['price_rub'] == price
                and regular and regular > price):
            single = regular
        conditional = {'unit_rub':price,'minimum':minimum,'requires_loyalty':bool(offer.get('requires_loyalty')),
                       'condition':(promotion or {}).get('condition'),'set_only':promotion is None}
    elif promotion and promotion['price_rub'] < price:
        conditional = {'unit_rub':promotion['price_rub'],'minimum':promotion['minimum_quantity'],
                       'requires_loyalty':bool(offer.get('requires_loyalty') or promotion.get('requires_loyalty')),
                       'condition':promotion.get('condition'),'set_only':False}
    bundle_total = (promotion or {}).get('bundle_total_rub')
    expiry = (promotion or {}).get('valid_until')
    if conditional and expiry:
        try:
            if datetime.fromisoformat(expiry) <= (at or datetime.now(timezone.utc)):
                conditional = None
        except (TypeError, ValueError):
            conditional = None
    if conditional and bundle_total is not None:
        conditional['set_only'] = True
    eligible = bool(conditional and (allow_loyalty or not conditional['requires_loyalty']))
    applies = bool(eligible and quantity >= conditional['minimum']
                   and (not conditional['set_only'] or quantity == conditional['minimum']))
    # The bundle description establishes one set. Terms for quantities above
    # that set can depend on the till and are left undisclosed.
    unknown_quantity = bool(eligible and bundle_total is not None and quantity > conditional['minimum'])
    payable = conditional['unit_rub'] if applies else None if unknown_quantity else single
    best = conditional['unit_rub'] if conditional else single
    reference = max(regular or 0,single or 0)
    def percent(value):
        return round(100 * (1 - value / reference), 1) if value is not None and reference > value else None
    def total(value, count):
        return float((Decimal(str(value)) * count).quantize(Decimal('0.01'))) if value is not None else None
    if conditional:
        conditional['minimum_total_rub'] = bundle_total if bundle_total is not None else total(
            conditional['unit_rub'],conditional['minimum'])
    payable_total = bundle_total if applies and bundle_total is not None else total(payable, quantity)
    return {'single_unit_rub':single,'conditional':conditional,'quantity':quantity,'applies':applies,
            'unit_rub':payable,'total_rub':payable_total,'best_unit_rub':best,
            'best_discount_percent':percent(best),'actual_discount_percent':percent(payable),
            'reference_rub':reference or None,
            'requires_loyalty':conditional['requires_loyalty'] if applies else bool(offer.get('requires_loyalty'))}


def apply_quantity_promotion(offer, request):
    promo = offer.quantity_promotion
    if not promo or promo.price_rub >= offer.price_rub or not checkout_prices(offer.model_dump(), request.quantity,
                                        allow_loyalty=request.allow_loyalty)['applies']:
        return offer
    # Source/cache values stay ordinary prices; applying a different quantity is reversible.
    result = offer.model_copy(deep=True)
    result.regular_price_rub, result.price_rub = offer.price_rub, promo.price_rub
    result.requires_loyalty = offer.requires_loyalty or promo.requires_loyalty
    result.applied_min_quantity = promo.minimum_quantity
    condition = 'набора из ' if promo.bundle_total_rub is not None else 'от '
    result.warnings.append(f'Цена за упаковку при покупке {condition}{promo.minimum_quantity} шт. В расчёте {request.quantity} шт.')
    return finalize_offer(result)


def product_key(offer, *, include_terms=True):
    """Identity inside one retailer/channel, never a cross-chain name guess."""
    key = (offer.source, offer.sales_channel, offer.catalog_product_id or offer.id,
           clean(offer.name).lower(), offer.amount, offer.amount_unit, offer.price_basis)
    return key + (offer.requires_loyalty, offer.applied_min_quantity) if include_terms else key


def distinct_offers(ordered_offers, limit):
    """Deduplicate the displayed list only; retain all observed branch prices."""
    products = {}
    for offer in ordered_offers:
        products.setdefault(product_key(offer), []).append(offer)
    rows = []
    for offers in islice(products.values(), limit):
        selected = offers[0].model_copy(deep=True)
        branches = {}
        for offer in sorted(offers, key=lambda o: (o.price_rub, _distance(o))):
            if not offer.store:
                continue
            # Preserve the price's own time/stock; a nearest-branch address must
            # never inherit a cheaper branch's price or fresh timestamp.
            key = (offer.store.id, offer.price_rub, offer.observed_at)
            branches.setdefault(key, {
                'store': offer.store.model_dump(), 'price_rub': offer.price_rub,
                'unit_price': offer.unit_price, 'unit_price_unit': offer.unit_price_unit,
                'requires_loyalty': offer.requires_loyalty,
                'applied_min_quantity': offer.applied_min_quantity,
                'observed_at': offer.observed_at, 'cache_hit': offer.cache_hit,
                'availability': offer.availability, 'stock': offer.stock,
                'url': offer.url,
            })
        selected.metrics['store_prices'] = list(branches.values())
        rows.append(selected)
    return rows, len(products)


def _distance(offer):
    return offer.store.distance_m if offer.store and offer.store.distance_m is not None else float('inf')


def discount_summary(groups, eligible_groups, limit):
    products, conditional = {}, {}
    for group in eligible_groups:
        for offer in groups[group]:
            # All these prices already passed the request's card/quantity rules.
            key = product_key(offer, include_terms=False) + (group,)
            # Non-sale prices must participate: an advertised discount can be
            # more expensive than the same product's ordinary price next door.
            products.setdefault(key, []).append(offer)
            promo = offer.quantity_promotion
            if promo and not offer.applied_min_quantity and promo.price_rub < offer.price_rub:
                key += (promo.minimum_quantity, promo.price_rub, promo.requires_loyalty, promo.bundle_total_rub, promo.valid_until)
                previous = conditional.get(key)
                if previous is None or _distance(offer) < _distance(previous):
                    conditional[key] = offer
    discounts = []
    for offers in products.values():
        # Choose the lower payable price, not the branch with the largest old price.
        lowest = min(o.price_rub for o in offers)
        discounted = [o for o in offers if o.price_rub == lowest
                      and o.regular_price_rub and o.regular_price_rub > o.price_rub]
        if not discounted:
            continue
        offer = min(discounted, key=_distance)
        same_price = {o.store.id:o.store.model_dump() for o in sorted(offers, key=_distance)
                      if o.price_rub == offer.price_rub and o.store}
        discounts.append({**offer.model_dump(),
            'discount_percent': round(100 * (1 - offer.price_rub / offer.regular_price_rub), 1),
            'saving_rub': round(offer.regular_price_rub - offer.price_rub, 2),
            'same_price_stores': list(same_price.values())})
    discounts.sort(key=lambda o: (-o['discount_percent'], -o['saving_rub']))
    conditional_rows = []
    for offer in conditional.values():
        prices = checkout_prices(offer.model_dump(),1)
        if not prices['conditional']:
            continue
        conditional_rows.append({**offer.model_dump(),
            'conditional_discount_percent': prices['best_discount_percent'],
            'minimum_purchase_rub': prices['conditional']['minimum_total_rub']})
    conditional_rows.sort(key=lambda o: -o['conditional_discount_percent'])
    return {'discount_offers': discounts[:limit], 'distinct_discount_count': len(discounts),
            'discount_offers_by_source': {source:[o for o in discounts if o['source'] == source][:min(limit, 10)]
                                          for source in sorted({o['source'] for o in discounts})},
            'conditional_discount_offers': conditional_rows[:limit],
            'conditional_discount_count': len(conditional_rows),
            'discount_note': 'Процент рассчитан от зачёркнутой цены продавца, для акции от нескольких упаковок при её отсутствии — от цены одной упаковки. В сравнении суммы покупки учитывается выбранное количество.'}
