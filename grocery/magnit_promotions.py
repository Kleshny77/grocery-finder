"""Interpret quantified in-store bundles from Magnit's own product terms."""
from datetime import datetime, timezone
from decimal import Decimal
import re

from .models import QuantityPromotion
from .normalize import clean, number


_TAG = re.compile(r'([1-9]\d?)\s*\+\s*([1-9]\d?) по карте', re.IGNORECASE)
_MINIMUM_TAG = re.compile(r'от ([2-9]|[1-9]\d) шт\.? по карте', re.IGNORECASE)
_NUMBERS = {2: 'два', 3: 'три', 4: 'четыре', 5: 'пять', 6: 'шесть'}


def published_minimum_price(data):
    """Keep the advertised pack price and minimum without establishing a single-pack price."""
    promotion = data.get('promotion') or {}
    if promotion.get('isPromotion') is not True or (data.get('weighted') or {}).get('isWeighted') is not False:
        return None
    labels = [clean(badge.get('text')) for badge in data.get('badges') or [] if isinstance(badge, dict)]
    minimums = [(text, match) for text in labels if (match := _MINIMUM_TAG.fullmatch(text))]
    price = data.get('price')
    if len(minimums) != 1 or type(price) is not int or price <= 0:
        return None
    text, match = minimums[0]
    minimum = int(match[1])
    return {'condition':text, 'minimum_quantity':minimum, 'requires_loyalty':True,
            'advertised_price_rub':price/100, 'minimum_total_rub':price*minimum/100}


def magnit_bundle(data, *, verified=None, clock=None):
    """Return one reviewed bundle. Listing labels alone need a matching detail."""
    promotion = data.get('promotion') or {}
    if promotion.get('isPromotion') is not True or (data.get('weighted') or {}).get('isWeighted'):
        return None
    end = promotion.get('endDate')
    try:
        now = clock or datetime.now(timezone.utc)
        if datetime.fromisoformat(end) <= now:
            return None
        if (start := promotion.get('startDate')) and datetime.fromisoformat(start) > now:
            return None
    except (TypeError, ValueError):
        return None
    badges = [(match, badge) for badge in data.get('badges', []) if isinstance(badge, dict)
              if (match := _TAG.fullmatch(clean(badge.get('text'))))]
    if len(badges) != 1:
        return None
    match, badge = badges[0]
    paid, free = map(int, match.groups())
    minimum = paid + free
    old, advertised = number(promotion.get('oldPrice')), number(data.get('price'))
    if minimum not in _NUMBERS or not old or not advertised or not 0 < advertised < old:
        return None
    if not old.is_integer() or not advertised.is_integer():
        return None
    # The catalog rounds its displayed per-item average. Calculate the bundle
    # from paid packages so rounding on every package cannot change the basket.
    average = Decimal(int(old)*paid) / minimum
    if abs(Decimal(int(advertised)) - average) >= 1:
        return None
    result = QuantityPromotion(price_rub=advertised/100, minimum_quantity=minimum,
        condition=clean(badge['text']), requires_loyalty=True, bundle_total_rub=old*paid/100,
        valid_until=end)
    if verified is not None:
        return (old/100, result) if verified == result else None
    text = clean(badge.get('description') or badge.get('markdownDescription')).casefold().replace('ё','е')
    if (re.search(r'купите\s+' + _NUMBERS[minimum] + r'\s+товар[аов]*\s+сразу', text)
            and 'покажете карту магнит плюс' in text and 'цена станет доакционной' in text
            and 'только в магазинах магнит' in text and 'доставку или самовывоз' in text):
        return old/100, result
    return None
