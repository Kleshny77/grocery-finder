"""Summarize the field evidence for exact variants of one Magnit branch menu."""

from collections import Counter, defaultdict

from .catalog_category_fields import nutrition_agrees
from .catalog_fields import catalog_field_coverage
from .coverage_signals import stamp
from .deep_catalog import PRICE_MAX_AGE_SECONDS, STOCK_MAX_AGE_SECONDS, freshness_policy


AGES = ('fresh', 'stale', 'expired', 'unknown')


def latest_agreeing(events, clock):
    dated = [(observed, value) for time, value in events
             if (observed := stamp(time)) is not None and observed <= clock]
    latest = max((time for time, _ in dated), default=None)
    facts = {value for time, value in dated if time == latest}
    return (facts.pop(), False) if len(facts) == 1 else (None, bool(facts))


def price_event(witness):
    if quote := witness['quantity_price']:
        scope = 'quantity_unknown_loyalty' if quote['requires_loyalty'] is None else 'quantity'
        age = quote['freshness']
        return age['observed_at'], (scope, age['state'], quote['minimum_quantity'],
                                    quote['advertised_price_rub'], quote['minimum_total_rub'],
                                    quote['condition'], quote['valid_until'])
    price = witness['price']
    if price['state'] != 'unknown':
        offer = witness['row']['offer']
        return price['observed_at'], ('comparable', price['state'], offer['price_rub'],
                                      offer.get('price_basis'), offer.get('requires_loyalty'),
                                      offer.get('price_valid_until'))
    return witness['observed_at'], ('unknown', 'unknown')


def stock_event(witness):
    stock = witness['stock']
    return stock['observed_at'] or witness['observed_at'], (stock['reported_state'], stock['state'])


def variant_coverage(variants, observations, clock):
    price_ages, stock_ages, stock_reports, fresh_quotes = Counter(), Counter(), Counter(), Counter()
    priced, availability, names, photos = set(), set(), set(), set()
    fresh_priced, fresh_stock = set(), set()
    nutrition = {}
    conflicts = Counter()
    photo_owners = defaultdict(set)
    for variant, witnesses in observations.items():
        for witness in witnesses:
            for key in witness['photos'].get('observed', ()):
                photo_owners[key].add(variant)

    for variant in variants:
        witnesses = observations.get(variant, ())
        if (any(w['identity_conflict'] for w in witnesses)
                or len({code for w in witnesses for code in w['gtins']}) > 1):
            conflicts['identity'] += 1
            witnesses = ()

        price, price_conflict = latest_agreeing(map(price_event, witnesses), clock)
        scope, price_age, *_ = price or ('unknown', 'unknown')
        if scope == 'comparable':
            priced.add(variant)
            if price_age == 'fresh':
                fresh_priced.add(variant)
        if price_age == 'fresh':
            fresh_quotes[scope] += 1
        price_ages[price_age if scope == 'comparable' else 'unknown'] += 1
        conflicts['price'] += int(price_conflict)

        stock, stock_conflict = latest_agreeing(map(stock_event, witnesses), clock)
        reported, stock_age = stock or ('unknown', 'unknown')
        if reported in ('available', 'unavailable') and stock_age != 'unknown':
            availability.add(variant)
            if stock_age == 'fresh':
                fresh_stock.add(variant)
        stock_reports[reported if stock_age == 'fresh' else 'unknown'] += 1
        stock_ages[stock_age] += 1
        conflicts['availability'] += int(stock_conflict)

        if any(w['exact_name'] for w in witnesses):
            names.add(variant)
        candidates = [keys for w in witnesses if (keys := w['photos'].get('verified'))]
        if any(all(photo_owners[key] == {variant} for key in keys) for keys in candidates):
            photos.add(variant)
        elif candidates:
            conflicts['shared_photo'] += 1

        labels = [label for w in witnesses if (label := w['nutrition'].get('values'))]
        checks = [label for w in witnesses for label in w['nutrition_checks']
                  if label and label.get('basis') in ('100g', '100ml')]
        if (any(w['nutrition']['state'] == 'conflicting' for w in witnesses)
                or labels and not all(nutrition_agrees(labels[0], label) for label in (*labels, *checks))):
            conflicts['nutrition'] += 1
        elif labels:
            nutrition[variant] = labels[0]['basis']

    return {
        'scope': 'observed_variants',
        'field_coverage': catalog_field_coverage(variants, price=priced, availability=availability,
                                                 exact_name=names, working_photo=photos, nutrition=nutrition),
        'freshness': freshness_policy(clock, PRICE_MAX_AGE_SECONDS, STOCK_MAX_AGE_SECONDS) | {
            'price': {age: price_ages[age] for age in AGES},
            'stock': {age: stock_ages[age] for age in AGES},
            'catalog_availability': {state: stock_reports[state] for state in ('available','unavailable','unknown')},
            'complete_cards': {'confirmed': len(fresh_priced & fresh_stock & names & photos & nutrition.keys()),
                               'total': len(variants)},
        },
        'price_options': {
            'fresh_comparable_prices': price_ages['fresh'],
            'fresh_quantity_quotes': fresh_quotes['quantity'],
            'fresh_quantity_quotes_unknown_loyalty': fresh_quotes['quantity_unknown_loyalty'],
            'without_fresh_quote': len(variants) - fresh_quotes.total(),
        },
        'conflicting_fields': {field: conflicts[field] for field in
                               ('identity', 'price', 'availability', 'shared_photo', 'nutrition')},
    }
