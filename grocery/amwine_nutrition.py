"""Published nutrition from the product narrative on exact Amwine cards."""
from dataclasses import dataclass, field
from html.parser import HTMLParser
import re

from .models import Nutrition


MAX_HTML_CHARS = 2_000_000
MAX_LABEL_CHARS = 32_768
MAX_DEPTH = 128
VOID_TAGS = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
HIDDEN_TAGS = frozenset({'script', 'style', 'template', 'noscript'})
HEADING = re.compile(r'(пищевая|энергетическая) ценность на 100\s*(г|мл)\.?')
MACRO_KEYS = {'белки':'protein', 'жиры':'fat', 'углеводы':'carbs'}
DECIMAL = r'[0-9]{1,4}(?:[.,][0-9]{1,4})?'
MACRO = re.compile(
    rf'\b(белки|жиры|углеводы)\s*(?:(?:[:–—]|-\s)\s*)?({DECIMAL})\s*г\b'
    r'(?!\s*(?:/|на\s+\d|(?:[-–—]\s*|до\s+)\d))'
)
ENERGY = re.compile(rf'({DECIMAL})\s*(ккал|кдж)\.?')


class AmbiguousNutrition(ValueError):
    """The HTML cannot be interpreted as one unambiguous product label."""


@dataclass(slots=True)
class Section:
    title: str | None = None
    content: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Entry:
    title: str | None = None
    sections: list[Section] = field(default_factory=list)


@dataclass(slots=True)
class Element:
    tag: str
    role: str | None = None
    hidden: bool = False


def normalized(text):
    return ' '.join(text.split()).casefold()


class LabelMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.entry = None
        self.section = None
        self.heading = None
        self.entries = []
        self.captured = 0

    def role(self, tag, classes):
        if self.entry is None:
            if tag == 'div' and 'product-narratives' in classes:
                return 'narratives'
            if tag == 'div' and 'product-narratives__entry' in classes and any(
                    node.role == 'narratives' for node in self.stack):
                return 'entry'
            return None

        if tag == 'div' and 'product-narratives__entry-head' in classes:
            return 'entry-head'
        if tag == 'h2' and 'product-narratives__entry-title' in classes and any(
                node.role == 'entry-head' for node in self.stack):
            return 'title'
        if tag == 'div' and 'product-narratives__entry-body' in classes:
            return 'entry-body'
        if tag == 'div' and 'crop-spoiler__wysiwyg' in classes and any(
                node.role == 'entry-body' for node in self.stack):
            return 'body'
        if tag == 'div' and 'h4' in classes and self.section is not None:
            return 'subheading'
        return None

    def handle_starttag(self, tag, attributes):
        if tag in VOID_TAGS:
            return
        if len(self.stack) >= MAX_DEPTH:
            raise AmbiguousNutrition
        attrs = dict(attributes)
        hidden = (tag in HIDDEN_TAGS or 'hidden' in attrs or attrs.get('aria-hidden') == 'true'
                  or bool(self.stack and self.stack[-1].hidden))
        role = None if hidden else self.role(tag, (attrs.get('class') or '').split())
        self.stack.append(Element(tag, role, hidden))
        if role == 'entry':
            self.entry = Entry()
        elif role == 'body':
            self.add_section(None)
        elif role in {'title', 'subheading'}:
            if self.heading is not None:
                raise AmbiguousNutrition
            self.heading = []

    def add_section(self, title):
        self.section = Section(title)
        self.entry.sections.append(self.section)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag == tag:
                # The WYSIWYG can contain nested paragraphs and nonstandard HTML.
                for node in reversed(self.stack[i:]):
                    self.finish(node.role)
                del self.stack[i:]
                return

    def finish(self, role):
        if role in {'title', 'subheading'}:
            heading = normalized(' '.join(self.heading))
            self.heading = None
            if role == 'title':
                if self.entry.title is not None and heading != self.entry.title:
                    raise AmbiguousNutrition
                self.entry.title = heading
            else:
                self.add_section(heading)
        elif role == 'body':
            self.section = None
        elif role == 'entry':
            self.entries.append(self.entry)
            self.entry = None

    def handle_data(self, text):
        if not self.stack or self.stack[-1].hidden or not text.strip():
            return
        if self.heading is not None:
            target = self.heading
        elif self.section is not None:
            target = self.section.content
        else:
            return
        self.captured += len(text)
        if self.captured > MAX_LABEL_CHARS:
            raise AmbiguousNutrition
        target.append(text)


def calories(text):
    parts = [ENERGY.fullmatch(part.strip()) for part in text.split('/')]
    if not all(parts) or len(parts) > 2:
        return None
    units = {part[2]:part[1] for part in parts}
    if len(units) == len(parts) and 'ккал' in units:
        return float(units['ккал'].replace(',', '.'))
    return None


def published_nutrition(html: str) -> Nutrition | None:
    if len(html) > MAX_HTML_CHARS or 'product-narratives' not in html:
        return None
    markup = LabelMarkup()
    try:
        markup.feed(html)
        markup.close()
    except AmbiguousNutrition:
        return None
    if markup.entry is not None:
        return None

    values, bases = {}, set()
    for entry in markup.entries:
        for section in entry.sections:
            title = entry.title if section.title is None else section.title
            if (heading := HEADING.fullmatch(title or '')) is None:
                continue
            bases.add('100g' if heading[2] == 'г' else '100ml')
            content = normalized(' '.join(section.content))
            if heading[1] == 'пищевая':
                fields = [(MACRO_KEYS[name],float(value.replace(',', '.'))) for name,value in MACRO.findall(content)]
            else:
                value = calories(content)
                fields = [] if value is None else [('kcal',value)]
            for name, value in fields:
                if values.setdefault(name, value) != value:
                    return None
    if len(bases) == 1 and values:
        return Nutrition(basis=bases.pop(), **values)
    return None
