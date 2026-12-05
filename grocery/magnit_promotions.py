"""Interpret quantified in-store bundles from Magnit's own product terms."""
from datetime import datetime, timezone
from decimal import Decimal
import re

from .models import QuantityPromotion
from .normalize import clean, number


_TAG = re.compile(r'([1-9]\d?)\s*\+\s*([1-9]\d?) по карте', re.IGNORECASE)
_MINIMUM_TAG = re.compile(r'(?:скидка )?от ([2-9]|[1-9]\d) шт\.?( по карте)?', re.IGNORECASE)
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
    return {'condition':text, 'minimum_quantity':minimum, 'requires_loyalty':True if match[2] else None,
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


def confirmed_detail_quantity_price(data, *, clock=None) -> dict | None:
    """Read a dated package quote after the caller has verified the exact card."""
    from .providers import magnit_multibuy_badge

    if not isinstance(data, dict):
        return None
    promotion, weighted, badges = (data.get(key) for key in ('promotion', 'weighted', 'badges'))
    price = data.get('price')
    if (not isinstance(promotion, dict) or promotion.get('isPromotion') is not True
            or not isinstance(weighted, dict) or weighted.get('isWeighted') is not False
            or type(price) is not int or price <= 0 or not isinstance(badges, list)
            or any(not isinstance(badge, dict) or any(
                badge.get(field) is not None and not isinstance(badge[field], str)
                for field in ('text', 'description', 'markdownDescription')) for badge in badges)):
        return None

    current = datetime.now(timezone.utc) if clock is None else clock
    if not isinstance(current, datetime) or current.utcoffset() is None:
        return None
    start, end = promotion.get('startDate'), promotion.get('endDate')
    try:
        if datetime.fromisoformat(end) <= current or (start is not None and datetime.fromisoformat(start) > current):
            return None
    except (TypeError, ValueError):
        return None

    conditional = [badge for badge in badges if magnit_multibuy_badge({'badges': [badge]})]
    if len(conditional) != 1:
        return None
    label = clean(conditional[0].get('text'))
    try:
        if _MINIMUM_TAG.fullmatch(label):
            quote = published_minimum_price(data)
            return {**quote, 'valid_until': end} if quote is not None else None
        if _TAG.fullmatch(label) and type(promotion.get('oldPrice')) is int:
            if match := magnit_bundle(data, clock=current):
                _, terms = match
                return {'condition': terms.condition, 'minimum_quantity': terms.minimum_quantity,
                        'requires_loyalty': terms.requires_loyalty, 'advertised_price_rub': terms.price_rub,
                        'minimum_total_rub': terms.bundle_total_rub, 'valid_until': terms.valid_until}
    except OverflowError:
        return None
    return None
