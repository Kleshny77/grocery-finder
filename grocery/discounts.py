"""Scoped price reductions and separately disclosed multi-buy conditions."""
from itertools import islice
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timezone
import re

from .normalize import finalize_offer


def price_is_current(valid_until, at=None):
    if valid_until is None:
        return True
    try:
        return datetime.fromisoformat(valid_until) > (at or datetime.now(timezone.utc))
    except (TypeError, ValueError):
        return False


def legacy_globus_weight_price(offer):
    """Old Globus snapshots stored a mass quote as a packet price."""
    sku = offer.get("catalog_product_id") or offer.get("id")
    return (offer.get("source") == "globus" and offer.get("sales_channel", "direct") == "direct"
            and offer.get("price_basis") != "kg" and isinstance(sku, str)
            and re.fullmatch(r"[0-9]{18}_KG", sku) is not None)


def checkout_prices(offer, quantity, *, allow_loyalty=True, at=None):
    """Keep the one-package price, the advertised option and the basket distinct."""
    legacy_weight = legacy_globus_weight_price(offer)
    weighted = offer.get('price_basis') in {'kg', 'liter'} or legacy_weight
    promotion = offer.get('quantity_promotion') if not weighted else None
    minimum = offer.get('applied_min_quantity') if not weighted else None
    price = offer.get('price_rub')
    regular = offer.get('regular_price_rub')
    card = bool(offer.get('requires_loyalty'))
    single_card = card
    single = price if not minimum else None
    conditional = None
    if price is not None and minimum:
        # Legacy ranked rows retained their one-pack price as regular_price_rub.
        if promotion and promotion['minimum_quantity'] == minimum and promotion['price_rub'] == price:
            single = offer.get('single_price_rub') or (regular if regular and regular > price else None)
            single_card = offer.get('single_requires_loyalty')
            if single_card is None:
                single_card = card
        conditional = {'unit_rub':price,'minimum':minimum,'requires_loyalty':card,
                       'condition':(promotion or {}).get('condition'),'set_only':promotion is None}
    elif promotion and price is not None and promotion['price_rub'] < price:
        conditional = {'unit_rub':promotion['price_rub'],'minimum':promotion['minimum_quantity'],
                       'requires_loyalty':bool(card or promotion.get('requires_loyalty')),
                       'condition':promotion.get('condition'),'set_only':False}
    bundle_total = (promotion or {}).get('bundle_total_rub')
    single_expiry = offer.get('price_valid_until')
    expiry = (promotion or {}).get('valid_until') or (single_expiry if minimum else None)
    reference_only = bool(offer.get('price_is_reference_only')) or legacy_weight
    personal = offer.get('price_audience') == 'personal'
    single_current = not reference_only and not personal and price_is_current(single_expiry, at)
    if conditional and (reference_only or personal or not price_is_current(expiry, at)):
        conditional = None
    if conditional and bundle_total is not None:
        conditional['set_only'] = True
    eligible = bool(conditional and (allow_loyalty or not conditional['requires_loyalty']))
    applies = bool(eligible and quantity >= conditional['minimum']
                   and (not conditional['set_only'] or quantity == conditional['minimum']))
    # The bundle description establishes one set. Terms for quantities above
    # that set can depend on the till and are left undisclosed.
    unknown_quantity = bool(eligible and bundle_total is not None and quantity > conditional['minimum'])
    eligible_single = single if single_current and (allow_loyalty or not single_card) else None
    weight_promotion = offer.get('weight_promotion')
    weight_conditional = None
    if (offer.get('price_basis') == 'kg' and eligible_single is not None
            and weight_promotion and 0 < weight_promotion['price_rub_per_kg'] < eligible_single):
        weight_conditional = {'unit_rub':weight_promotion['price_rub_per_kg'],
                              'minimum_weight_g':weight_promotion['minimum_weight_g'],
                              'condition':weight_promotion['condition'],'requires_loyalty':single_card}
    payable = conditional['unit_rub'] if applies else None if unknown_quantity else eligible_single
    best = conditional['unit_rub'] if eligible else eligible_single
    if weight_conditional:
        best = weight_conditional['unit_rub']
    reference = max(regular or 0, single or 0)

    def percent(value):
        return round(100 * (1 - value / reference), 1) if value is not None and reference > value else None
    def total(value, count):
        return float((Decimal(str(value)) * count).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)) if value is not None else None
    if conditional:
        conditional['minimum_total_rub'] = bundle_total if bundle_total is not None else total(
            conditional['unit_rub'],conditional['minimum'])
    payable_total = None
    if not weighted:
        payable_total = bundle_total if applies and bundle_total is not None else total(payable, quantity)
    rate = {'price_basis':offer.get('price_basis', 'package'), 'amount':offer.get('amount'),
            'amount_unit':offer.get('amount_unit', 'unknown'), 'channel':offer.get('sales_channel'),
            'observed_at':offer.get('observed_at'), 'cached':bool(offer.get('cache_hit'))}
    options = []
    if single is not None:
        kind = 'personal' if personal else 'club' if single_card else 'promotion' if regular and regular > single else 'ordinary'
        options.append(rate | {'kind':kind, 'unit_rub':single, 'valid_until':single_expiry,
                               'condition':offer.get('price_condition'), 'requires_loyalty':single_card,
                               'eligible':eligible_single is not None})
    if conditional:
        options.append(rate | conditional | {'kind':'multi_buy','valid_until':expiry,'eligible':eligible})
    if weight_conditional:
        options.append(rate | weight_conditional | {'kind':'weight_threshold','valid_until':single_expiry,'eligible':True})
    if regular is not None and regular != single:
        options.append(rate | {'kind':'crossed_out_reference','unit_rub':regular,'eligible':False,
                               'valid_until':None,'condition':None})
    if offer.get('bank_price_rub') is not None:
        options.append(rate | {'kind':'bank','unit_rub':offer['bank_price_rub'],'eligible':False,
                               'valid_until':None,'condition':offer.get('bank_price_condition')})
    result = {'single_unit_rub':single if single_current else None,'conditional':conditional,
            'quantity':quantity,'applies':applies,'unit_rub':payable,'total_rub':payable_total,'best_unit_rub':best,
            'best_discount_percent':percent(best),'actual_discount_percent':percent(payable),
            'reference_rub':reference or None,'price_options':options,
            'requires_loyalty':conditional['requires_loyalty'] if applies else single_card}
    if weight_conditional:
        result['weight_conditional'] = weight_conditional
    if legacy_weight:
        result.update(weighted_rate_unverified=True, reference_rub=None, price_options=[])
    return result


def apply_quantity_promotion(offer, request):
    promo = offer.quantity_promotion
    if not promo or promo.price_rub >= offer.price_rub or not checkout_prices(offer.model_dump(), request.quantity,
                                        allow_loyalty=request.allow_loyalty)['applies']:
        return offer
    # Source/cache values stay ordinary prices; applying a different quantity is reversible.
    result = offer.model_copy(deep=True)
    result.single_price_rub = offer.price_rub
    result.regular_price_rub = offer.regular_price_rub or offer.price_rub
    result.price_rub = promo.price_rub
    result.single_requires_loyalty = offer.requires_loyalty
    result.requires_loyalty = offer.requires_loyalty or promo.requires_loyalty
    result.applied_min_quantity = promo.minimum_quantity
    condition = 'набора из ' if promo.bundle_total_rub is not None else 'от '
    result.warnings.append(f'Цена за упаковку при покупке {condition}{promo.minimum_quantity} шт. В расчёте {request.quantity} шт.')
    return finalize_offer(result)


def product_key(offer, *, include_terms=True):
    """Identity inside one retailer/channel, never a cross-chain name guess."""
    from .product_identity import listing_sku
    key = (offer.sales_channel, *listing_sku(offer))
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
                'price_basis': offer.price_basis,
                'unit_price': offer.unit_price, 'unit_price_unit': offer.unit_price_unit,
                'requires_loyalty': offer.requires_loyalty,
                'applied_min_quantity': offer.applied_min_quantity,
                'observed_at': offer.observed_at, 'cache_hit': offer.cache_hit,
                'availability': offer.availability, 'stock': offer.stock,
                'availability_observation': offer.metrics.get('availability_observation'),
                'catalog_availability': offer.metrics.get('catalog_availability'),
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
            weight = offer.weight_promotion
            if offer.price_basis == 'kg' and weight and weight.price_rub_per_kg < offer.price_rub:
                key += ('weight',weight.minimum_weight_g,weight.price_rub_per_kg,offer.requires_loyalty,
                        offer.price_valid_until,offer.price_rub,max(offer.regular_price_rub or 0,offer.price_rub))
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
        if not (prices['conditional'] or prices.get('weight_conditional')):
            continue
        conditional_rows.append({**offer.model_dump(),
            'conditional_discount_percent': prices['best_discount_percent'],
            'minimum_purchase_rub': prices['conditional']['minimum_total_rub'] if prices['conditional'] else None})
    conditional_rows.sort(key=lambda o: -o['conditional_discount_percent'])
    return {'discount_offers': discounts[:limit], 'distinct_discount_count': len(discounts),
            'discount_offers_by_source': {source:[o for o in discounts if o['source'] == source][:min(limit, 10)]
                                          for source in sorted({o['source'] for o in discounts})},
            'conditional_discount_offers': conditional_rows[:limit],
            'conditional_discount_count': len(conditional_rows),
            'discount_note': 'Процент рассчитан от зачёркнутой цены продавца. При её отсутствии для условной акции используется обычная ставка. В сравнении суммы покупки учитывается выбранное количество.'}
