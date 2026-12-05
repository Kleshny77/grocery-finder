"""Pure checks for Magnolia's published navigation and category windows.

Menu hierarchy is public navigation, never evidence of a branch's assortment.
The caller independently verifies the selected branch on every category page.
"""
from html.parser import HTMLParser
import re
from typing import TypedDict
from urllib.parse import parse_qsl, urlsplit

from .normalize import clean


BASE = 'https://shop.mgnl.ru'
MENU_PATH = '/local/templates/mgnl_v2/ajax/catalog-menu.php'
CATEGORY_PAGER_KEY = 'PAGEN_1'
CATEGORY_SCOPE = 'published_product_category'
_PATH = re.compile(r'/catalog/(?:[A-Za-z0-9_-]+/){1,16}')
_MENU_LABEL_CLASSES = frozenset({'m-megamenu__root', 'm-megamenu__group-title', 'm-megamenu__link'})


class PublishedCategory(TypedDict):
    path: str
    title: str
    path_titles: list[dict[str, str]]


def _menu_url(url):
    if not isinstance(url,str) or not url or any(char.isspace() for char in url) or '#' in url:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme or parts.netloc:
            if parts.scheme != 'https' or parts.netloc != 'shop.mgnl.ru':
                return None
        elif not url.startswith('/') or url.startswith('//'):
            return None
        pairs = parse_qsl(parts.query,keep_blank_values=True,strict_parsing=True)
    except ValueError:
        return None
    query = dict(pairs)
    if (parts.path != MENU_PATH or len(pairs) != 2 or set(query) != {'view','v'} or query['view'] != 'mega'
            or not re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}',query['v'])):
        return None
    return BASE+MENU_PATH+'?view=mega&v='+query['v']


class _MenuSource(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls = []

    def handle_starttag(self,tag,attrs):
        attrs = dict(attrs)
        if attrs.get('id') == 'mgnl-megamenu':
            self.urls.append(attrs.get('data-src'))


def category_menu_url(home_html):
    if not isinstance(home_html,str) or len(home_html) > 2097152:
        raise ValueError('category_menu_unverified')
    parser = _MenuSource()
    parser.feed(home_html)
    parser.close()
    if len(parser.urls) != 1 or not (url := _menu_url(parser.urls[0])):
        raise ValueError('category_menu_unverified')
    return url


def _parts(url):
    if not isinstance(url,str) or not url or any(char.isspace() for char in url) or '#' in url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        if parts.scheme != 'https' or parts.netloc != 'shop.mgnl.ru':
            return None
    elif not url.startswith('/') or url.startswith('//'):
        return None
    return parts if _PATH.fullmatch(parts.path) else None


def category_path(url):
    parts = _parts(url)
    return parts.path if parts is not None and '?' not in url else None


class _Menu(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = None
        self.labels = []
        self.links = {}

    def handle_starttag(self,tag,attrs):
        if tag != 'a':
            return
        if self.active is not None:
            raise ValueError('category_menu_unverified')
        attrs = dict(attrs)
        if _MENU_LABEL_CLASSES.intersection((attrs.get('class') or '').split()):
            self.active = category_path(attrs.get('href'))
            self.labels = []

    def handle_data(self,data):
        if self.active is not None:
            self.labels.append(data)

    def handle_endtag(self,tag):
        if tag != 'a' or self.active is None:
            return
        path, title = self.active, clean(''.join(self.labels))
        self.active = None
        if not title:
            raise ValueError('category_menu_unverified')
        if path in self.links and self.links[path] != title:
            raise ValueError('category_menu_changed')
        self.links[path] = title


def _menu_checked(menu):
    if (not isinstance(menu,dict) or not menu or len(menu) > 4096
            or any(category_path(path) != path or not isinstance(title,str) or not title or clean(title) != title
                   for path,title in menu.items())):
        raise ValueError('category_menu_unverified')
    for path in menu:
        segments = path.strip('/').split('/')
        for end in range(2,len(segments)):
            if '/'+'/'.join(segments[:end])+'/' not in menu:
                raise ValueError('category_menu_hierarchy_unverified')
    return menu


def published_categories(text, *, source_url=None):
    """Only call with the official menu response, preserving its actual URL."""
    if (source_url is not None and _menu_url(source_url) is None
            or not isinstance(text,str) or len(text) > 2097152):
        raise ValueError('category_menu_unverified')
    parser = _Menu()
    parser.feed(text)
    parser.close()
    if parser.active is not None:
        raise ValueError('category_menu_unverified')
    return _menu_checked(parser.links)


def _category_target(value, menu) -> PublishedCategory:
    if not isinstance(value,str):
        raise ValueError('category_not_in_published_menu')
    value = clean(value)
    value = re.sub(r'^категория\s+','',value,flags=re.I)
    path = category_path(value)
    if path is not None:
        matches = [path] if path in menu else []
    else:
        matches = [path for path,title in menu.items() if title.casefold() == value.casefold()]
    if len(matches) != 1:
        raise ValueError('category_not_in_published_menu' if not matches else 'category_title_ambiguous')
    path, = matches
    segments = path.strip('/').split('/')
    hierarchy = ['/'+'/'.join(segments[:end])+'/' for end in range(2,len(segments)+1)]
    return {'path':path,'title':menu[path],
            'path_titles':[{'path':parent,'title':menu[parent]} for parent in hierarchy]}


def category_target(value, menu) -> PublishedCategory:
    return _category_target(value, _menu_checked(menu))


def category_targets(selectors: list[str] | None, menu) -> tuple[PublishedCategory, ...]:
    menu = _menu_checked(menu)
    if selectors is None:
        return tuple(_category_target(path, menu) for path in menu)
    selected = {}
    for selector in selectors:
        category = _category_target(selector, menu)
        selected.setdefault(category['path'], category)
    return tuple(selected.values())


def category_page_matches(url,path,page):
    if type(page) is not int or page < 1 or category_path(path) != path:
        return False
    parts = _parts(url)
    if parts is None or parts.path != path:
        return False
    return (parts.query == f'{CATEGORY_PAGER_KEY}={page}'
            or page == 1 and not parts.query and '?' not in url)


class _Window(HTMLParser):
    VOID = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
    EMPTY_CLASSES = {'m-catalog__empty','m-empty'}
    EMPTY_SECTION = 'В вашем магазине сейчас нет товаров из этого раздела.'
    EMPTY_SUGGESTION = 'Загляните в соседние разделы или выберите другой адрес.'

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.headings = []
        self.heading = None
        self.heading_head = None
        self.counts = []
        self.native_ids = []
        self.metadata_captures = []
        self.next_links = []
        self.terminal = False
        self.empty_blocks = 0
        self.empty_texts = []
        self.has_product_cards = False

    def _page_head(self):
        return next((classes for tag, classes in reversed(self.stack)
                     if tag == 'div' and 'm-page-head' in classes), None)

    def handle_starttag(self,tag,attrs):
        attrs = dict(attrs)
        classes = set((attrs.get('class') or '').split())
        if tag == 'h1':
            if self.heading is not None:
                raise ValueError('category_context_unverified')
            self.heading = []
            self.heading_head = self._page_head()
        if tag == 'span' and 'm-page-head__count' in classes and (head := self._page_head()) is not None:
            text = []
            self.counts.append((head, text))
            self.metadata_captures.append((len(self.stack), text))
        if tag == 'div' and attrs.get('id') == 'kea-marker-category-id' and 'm-catalog__kea' in classes:
            text = []
            self.native_ids.append(text)
            self.metadata_captures.append((len(self.stack), text))
        if tag == 'article' and 'data-m-product' in attrs:
            self.has_product_cards = True
        if tag == 'div' and self.EMPTY_CLASSES <= classes:
            self.empty_blocks += 1
        if (tag == 'p' and 'm-empty__text' in classes
                and any(parent == 'div' and self.EMPTY_CLASSES <= group for parent,group in self.stack)):
            text = []
            self.empty_texts.append(text)
            self.metadata_captures.append((len(self.stack), text))
        if (tag == 'link' and attrs.get('rel') == 'next'
                or tag == 'a' and attrs.get('aria-label') == 'Следующая страница'):
            self.next_links.append(attrs.get('href'))
        if tag == 'use':
            href = attrs.get('xlink:href',attrs.get('href',''))
            if (isinstance(href,str) and href.endswith('#chevron-right')
                    and any(parent == 'nav' and 'm-pager' in group for parent,group in self.stack)
                    and any(parent == 'span' and {'m-pager__item','is-disabled'} <= group for parent,group in self.stack)):
                self.terminal = True
        if tag not in self.VOID:
            self.stack.append((tag,classes))

    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_data(self,data):
        if self.heading is not None:
            self.heading.append(data)
        for _, capture in self.metadata_captures:
            capture.append(data)

    def handle_endtag(self,tag):
        if tag == 'h1' and self.heading is not None:
            self.headings.append(clean(''.join(self.heading)))
            self.heading = None
        for index in range(len(self.stack)-1,-1,-1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                self.metadata_captures = [(depth, capture) for depth, capture in self.metadata_captures if depth < index]
                break

    def publisher_metadata(self):
        if self.metadata_captures:
            raise ValueError('category_context_unverified')
        counts = [clean(''.join(value)) for head, value in self.counts if head is self.heading_head]
        if len(counts) > 1 or len(self.native_ids) > 1:
            raise ValueError('category_context_unverified')
        total = None
        if counts:
            match = re.fullmatch(r'([0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3}){1,2}) (?:товар|товара|товаров)',
                                 counts[0].casefold())
            if not match:
                raise ValueError('category_context_unverified')
            total = int(match[1].replace(' ', ''))
        native_id = None
        if self.native_ids:
            native = clean(''.join(self.native_ids[0]))
            if not re.fullmatch(r'[1-9][0-9]{0,15}', native):
                raise ValueError('category_context_unverified')
            native_id = int(native)
        return total, native_id

    def published_empty(self):
        if self.empty_blocks != 1 or len(self.empty_texts) != 1:
            return False
        message = clean(''.join(self.empty_texts[0]))
        return message in {self.EMPTY_SECTION, f'{self.EMPTY_SECTION} {self.EMPTY_SUGGESTION}'}


def validate_category_window(text, *, url,path,title,page):
    if not category_page_matches(url,path,page):
        raise ValueError('category_page_context_unverified')
    if not isinstance(text,str) or not isinstance(title,str) or not clean(title):
        raise ValueError('category_context_unverified')
    parser = _Window()
    parser.feed(text)
    parser.close()
    if parser.heading is not None or parser.headings != [clean(title)]:
        raise ValueError('category_context_unverified')
    following = set()
    for link in parser.next_links:
        if not category_page_matches(link,path,page+1):
            raise ValueError('category_pagination_context_changed')
        following.add(BASE+path+f'?{CATEGORY_PAGER_KEY}={page+1}')
    if parser.terminal and following:
        raise ValueError('category_pagination_context_changed')
    declared_total, native_category_id = parser.publisher_metadata()
    if parser.published_empty():
        if (page != 1 or native_category_id is None or following or parser.has_product_cards
                or declared_total not in (0,None)):
            raise ValueError('category_pagination_context_changed')
        declared_total = 0
    if not following and not parser.terminal and declared_total is None:
        raise ValueError('category_pagination_unverified')
    return {'title':clean(title),'next_url':next(iter(following),None),
            'next_page':page+1 if following else None,'terminal':parser.terminal,
            'declared_total':declared_total,'native_category_id':native_category_id}
