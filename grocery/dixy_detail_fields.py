"""Public content of one exact Dixy card, independent of branch quotes."""
from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import math
import re
from urllib.parse import urljoin, urlsplit

from .deep_catalog import kbju_complete
from .dixy import BASE, product_detail
from .market import canonical_text
from .normalize import amount_from_name, clean
from .product_media import image_url


@dataclass
class _Node:
    tag: str
    classes: set[str] = field(default_factory=set)
    content: list = field(default_factory=list)

    def children(self, tag, class_name):
        return [child for child in self.content if isinstance(child, _Node)
                and child.tag == tag and class_name in child.classes]

    def text(self):
        return ''.join(child.text() if isinstance(child, _Node) else child for child in self.content)


class _Props(HTMLParser):
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = [_Node('root')]
        self.nodes = []

    def _open(self, tag, attrs, *, closed=False):
        if len(self.nodes) >= 4096 or len(self.stack) >= 64:
            raise ValueError('rendered_props_limit')
        node = _Node(tag, set((dict(attrs).get('class') or '').split()))
        self.stack[-1].content.append(node)
        self.nodes.append(node)
        if not closed and tag not in self.VOID:
            self.stack.append(node)

    def handle_starttag(self, tag, attrs):
        self._open(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        self._open(tag, attrs, closed=True)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if len(self.stack) <= 1 or self.stack[-1].tag != tag:
            raise ValueError('rendered_props_structure')
        self.stack.pop()

    def handle_data(self, data):
        self.stack[-1].content.append(data)


_FIELDS = {'калории': 'kcal', 'ккал': 'kcal', 'белки': 'protein', 'жиры': 'fat',
           'углеводы': 'carbs', 'клетчатка': 'fiber', 'пищевые волокна': 'fiber'}
_BASIS = re.compile(r'пищевая ценность\s+(?:в|на)\s+100\s*(г|мл)', re.I)
_DECIMAL = r'[0-9]+(?:[.,][0-9]+)?'
_NUTRIENT_VALUE = {unit: re.compile(rf'({_DECIMAL})(?:\s*[-–—−]\s*({_DECIMAL}))?(?:\s*{unit})?')
                   for unit in ('г','ккал')}


def nutrient_value(text, unit):
    match = _NUTRIENT_VALUE[unit].fullmatch(clean(text).casefold())
    if not match:
        return None
    low = float(match[1].replace(',', '.'))
    high = float(match[2].replace(',', '.')) if match[2] else low
    if not math.isfinite(low) or not math.isfinite(high) or low > high:
        return None
    return low if low == high else [low,high]


def dixy_nutrition(markup):
    if not isinstance(markup, str) or not markup or len(markup) > 262144:
        return None
    parser = _Props()
    try:
        parser.feed(markup)
        parser.close()
        if len(parser.stack) != 1:
            return None
    except (ValueError, RecursionError):
        return None
    tables = []
    for holder in parser.nodes:
        if holder.tag != 'div' or 'detail-data__holder' not in holder.classes:
            continue
        headings = holder.children('span', 'title')
        if not any(clean(node.text()).casefold().startswith('пищевая ценность') for node in headings):
            continue
        if len(headings) != 1 or not (basis := _BASIS.fullmatch(clean(headings[0].text()))):
            return None
        blocks = holder.children('div', 'block')
        if len(blocks) != 1 or not (rows := blocks[0].children('div', 'block__wrap')):
            return None
        observed = {}
        for row in rows:
            labels, numbers = row.children('p', 'text'), row.children('span', 'block__title')
            if len(labels) != 1 or len(numbers) != 1:
                return None
            key = _FIELDS.get(clean(labels[0].text()).casefold())
            if key is None:
                continue
            value = nutrient_value(numbers[0].text(), 'ккал' if key == 'kcal' else 'г')
            if key in observed and observed[key] != value:
                return None
            observed[key] = value
        exact = {key:value for key,value in observed.items() if isinstance(value,float)}
        ranges = {key:value for key,value in observed.items() if isinstance(value,list)}
        if not exact and not ranges:
            return None
        tables.append({'basis': '100g' if basis[1].casefold() == 'г' else '100ml', **exact,
                       **({'ranges':ranges} if ranges else {})})
    return tables[0] if tables and all(table == tables[0] for table in tables) else None


def preferred_nutrition(public, address):
    """Reuse a full address label only if a later partial label agrees with it."""
    has_published_ranges = isinstance(public,dict) and bool(public.get('ranges'))
    if has_published_ranges or kbju_complete(public) or not kbju_complete(address):
        return public
    if public is None:
        return address
    if not isinstance(public,dict) or public.get('basis') != address['basis']:
        return public
    shared = [field for field in _FIELDS.values() if public.get(field) is not None and address.get(field) is not None]
    return address if shared and all(public[field] == address[field] for field in shared) else public


def _photo(value):
    if not isinstance(value, str):
        return None
    try:
        url = image_url('dixy', urljoin(BASE, value))
        if not url:
            return None
        name = urlsplit(url).path.rsplit('/', 1)[-1].casefold()
    except ValueError:
        return None
    if name.endswith('.svg') or re.search(r'(?:^|[-_])(?:placeholder|img[-_]?product|no[-_]?(?:image|photo))(?:[-_.]|$)', name):
        return None
    return url


def dixy_photo_urls(data):
    photos = [data.get('src')]
    previews = data.get('previews')
    if isinstance(previews, dict):
        previews = [previews]
    if isinstance(previews, list):
        photos.extend(row.get('src') for row in previews if isinstance(row, dict))
    return list(dict.fromkeys(url for value in photos if (url := _photo(value))))


def dixy_public_fields(text, *, article, product_id, title, observed_at):
    result = {'status': 'variant_unverified', 'exact_name': None, 'nutrition': None,
              'photo_candidates': [], 'observed_at': observed_at}
    if (not isinstance(text, str) or not isinstance(article, str) or not article
            or type(product_id) not in (str, int) or not re.fullmatch(r'[1-9][0-9]*', str(product_id))
            or not isinstance(title, str) or not clean(title)):
        return result
    try:
        data = product_detail(text, str(product_id), article)
    except (AttributeError, TypeError, ValueError):
        return result
    if not isinstance(data, dict) or not isinstance(data.get('title'), str):
        return result
    exact_name = clean(data['title'])
    if (canonical_text(exact_name) != canonical_text(clean(title))
            or amount_from_name(exact_name) != amount_from_name(title)):
        return result
    return {**result, 'status': 'verified', 'exact_name': exact_name,
            'nutrition': dixy_nutrition(data.get('renderedProps')), 'photo_candidates': dixy_photo_urls(data)[:2]}
