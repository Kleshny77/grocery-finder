"""Conservative cross-chain matching of complete product names or verified GTINs.

No fuzzy/LLM joins: flavour, negations, form, fat and counts remain in identity.
"""
import re
from collections import defaultdict
from .discounts import product_key
from .normalize import amount_from_name
from .offer_state import fresh_observation
from .purchase_mode import purchase_channel

ALIASES = {'эвервесс': 'evervess', 'эвервес': 'evervess', 'риттер спорт': 'ritter sport',
           'coca-cola': 'coca cola', 'теос':'teos', 'эпика':'epica', 'нескафе':'nescafe',
           'жардин':'jardin', 'фреско':'fresco', 'милка':'milka', 'фрамбини':'frambini',
           'франбини':'frambini', 'франуи':'franui', 'пепси':'pepsi', 'cola':'кола'}
BRANDS = ('evervess', 'ritter sport', 'добрый', 'простоквашино', 'экомилк', 'савушкин',
          'teos', 'теос', 'эпика', 'epica', 'даниссимо', 'махеев', 'фрутоняня',
          'монарх', 'nescafe', 'нескафе', 'jardin', 'жардин', 'fresco', 'фреско',
          'coca cola', 'pepsi', 'черноголовка', 'мираторг', 'индилайт', 'петелинка',
          'белевская мануфактура', 'franui', 'frambini', 'бон пари', 'milka', 'милка')
ALIAS_PATTERNS = [(re.compile(r'(?<!\w)'+re.escape(before)+r'(?!\w)'),after)
                  for before,after in sorted(ALIASES.items(),key=lambda pair:-len(pair[0]))]


def canonical_text(value):
    text = (value or '').lower().replace('ё', 'е').replace(',', '.')
    for pattern, after in ALIAS_PATTERNS:
        text = pattern.sub(after,text)
    return text


def variant_name_tokens(name, package):
    name = canonical_text(name)
    suffix = re.search(r'(?<![a-zа-я0-9])\d+(?:\.\d+)?\s*(?:кг|г|мл|л|шт)\.?$', name)
    if suffix and package[0] is not None and amount_from_name(suffix[0]) == package:
        name = name[:suffix.start()]
    return re.findall(r'[a-zа-я]+|\d+(?:\.\d+)?|%', name)


BRAND_PATTERNS = [(brand,re.compile(r'(?<!\w)'+re.escape(brand)+r'(?!\w)'))
                  for brand in map(canonical_text,BRANDS)]


def canonical_brand(offer):
    if offer.brand: return canonical_text(offer.brand).strip()
    text = canonical_text(offer.name)
    return next((brand for brand,pattern in BRAND_PATTERNS if pattern.search(text)),None)


def identity(offer, *, ignore_size=False):
    if not offer.amount or offer.amount_unit not in {'g', 'ml', 'piece'}:
        return None
    size = (offer.amount_unit, offer.price_basis) if ignore_size else (offer.amount, offer.amount_unit, offer.price_basis)
    if not ignore_size and offer.package_revision:
        size += ('revision', offer.package_revision)
    if offer.gtin and offer.gtin_verified and not ignore_size:
        return ('gtin', offer.gtin, *size)
    text = canonical_text(offer.name)
    brand = canonical_brand(offer)
    if not brand:
        return None
    # Only the explicit size is redundant. All other numbers and negations stay.
    text = re.sub(r'\b\d+(?:\.\d+)?\s*(?:kg|g|ml|l|кг|г|гр|мл|л|шт|pcs)(?=\W|$)', ' ', text)
    tokens = re.findall(r'[a-zа-я0-9]+(?:\.[0-9]+)?|%', text)
    if len(tokens) < 3:
        return None
    return ('exact_name', brand, tuple(sorted(tokens)), *size)


def fresh(offer, seconds=600):
    return fresh_observation(offer.observed_at, max_age=seconds, cached=offer.cache_hit)


def price_row(o):
    return {key: getattr(o, key) for key in ('id', 'source', 'name', 'sales_channel', 'price_rub',
        'amount', 'amount_unit', 'price_basis', 'unit_price', 'unit_price_unit', 'observed_at', 'cache_hit',
        'requires_loyalty', 'applied_min_quantity', 'price_condition', 'fulfillment', 'store_context_verified', 'availability', 'stock', 'stock_observed_at', 'stock_evidence', 'price_valid_until', 'url')} | {
        'store': o.store.model_dump() if o.store else None,
        'catalog_verified_address': o.catalog_verified_address}


def _market_scope(offer):
    scope = offer.metrics.get('access_group')
    if offer.sales_channel == 'palych_pickup_preorder':
        return scope, 'pickup_preorder'
    mode = purchase_channel(offer.model_dump(include={
        'source', 'sales_channel', 'fulfillment', 'store_context_verified', 'store'}))
    # Keep ordinary pickup separate from shelf prices. Unclassified legacy
    # observations retain their existing access scope, including address scopes.
    return scope, 'online_pickup' if mode == 'online_pickup' else None


def attach_market(offers):
    groups = defaultdict(list)
    for offer in offers:
        key = identity(offer)
        if key and fresh(offer):
            # Do not mix a shelf comparison with delivered/catalog prices.
            scope = _market_scope(offer)
            groups[(key, scope)].append(offer)
    for offer in offers:
        key = identity(offer)
        peers = groups.get((key, _market_scope(offer)), []) if fresh(offer) else []
        alternatives = [p for p in peers if p.source != offer.source]
        lowest = min(alternatives, key=lambda p: p.price_rub, default=None)
        offer.metrics['market'] = {
            'status': 'matched' if lowest else 'no_exact_current_match',
            'identity_basis': key[0] if key else None,
            'matching_note': ('Совпали проверенный штрихкод и фасовка.' if key and key[0]=='gtin' else
                              'Совпали нормализованные марка, слова названия, числа и фасовка; известные варианты написания марки объединены.' if key else
                              'Недостаточно данных для точного сопоставления.'),
            'other_chain_count': len({p.source for p in alternatives}),
            'other_chain_min_rub': lowest.price_rub if lowest else None,
            'saving_vs_other_chain_rub': round(lowest.price_rub - offer.price_rub, 2) if lowest else None,
            'saving_vs_other_chain_percent': round(100 * (1 - offer.price_rub / lowest.price_rub), 1) if lowest else None,
            'cheapest_alternative': price_row(lowest) if lowest else None,
            'note': 'Среди найденных точных совпадений; не среднерыночная цена.'}
    comparisons = []
    for (key, (scope, _)), items in groups.items():
        if len({o.source for o in items}) < 2:
            continue
        unique = {}
        for o in sorted(items, key=lambda x: x.price_rub):
            unique.setdefault((o.source, o.sales_channel, o.store.id if o.store else '',
                               o.requires_loyalty, o.applied_min_quantity), o)
        rows = list(unique.values())
        comparisons.append({'identity_basis': key[0], 'access_group': scope,
                            'matching_note':rows[0].metrics['market']['matching_note'],
                            'name': rows[0].name, 'prices': [price_row(o) for o in rows]})
    return comparisons


def deal_key(offer):
    # A known cross-chain identity avoids a repeated product in a broad shortlist.
    return identity(offer) or product_key(offer, include_terms=False)
