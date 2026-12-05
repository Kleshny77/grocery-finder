"""Publish selectable watch results at a stable local report URL."""
from datetime import datetime
from html import escape
import math
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, urlsplit

from .models import SearchRequest
from .offer_state import catalog_availability_observation
from .product_links import live_magnit_url, live_pyaterochka_url

from .wishlist import Wishlist, key_of

MOSCOW = ZoneInfo("Europe/Moscow")
REPORT_THEME = (
    ':root{color-scheme:only dark;background:#151b19;color:#edf3ef;accent-color:#8fdbb2}'
    'a{color:#9bcaff}a:visited{color:#cbb8f8}'
    ':focus-visible{outline:2px solid #8fdbb2;outline-offset:2px}'
)


def price_text(offer, value, quote=None):
    if value is None:
        return '—'
    basis = offer.get('price_basis')
    options = [option for option in (quote or {}).get('price_options', offer.get('price_options') or [])
               if option.get('unit_rub') == value and option.get('price_basis') in {'kg', 'liter'}]
    if options and len({option['price_basis'] for option in options}) == 1:
        basis = options[0]['price_basis']
    if (quote or {}).get('weighted_rate_unverified'):
        basis = None
    return f'{value:.2f} ₽' + {'kg': ' / кг', 'liter': ' / л'}.get(basis, '')


def weight_price_html(offer):
    fields = (offer.get('metrics') or {}).get('weight_price') if offer.get('source') == 'globus' else None
    if not isinstance(fields, dict):
        return ''
    def positive(value):
        return type(value) in (int, float) and math.isfinite(value) and value > 0
    rows = []
    if positive(fields.get('display_price_rub')) and positive(fields.get('display_mass_g')):
        rows.append(f'На сайте: {fields["display_price_rub"]:.2f} ₽ / {fields["display_mass_g"]:g} г')
    if positive(fields.get('estimated_piece_rub')) and positive(fields.get('estimated_piece_g')):
        unit = fields.get('estimated_piece_unit')
        piece = f'1 {unit}; ' if unit in {'шт', 'уп'} else ''
        rows.append(f'≈ {fields["estimated_piece_rub"]:.2f} ₽ за {fields["estimated_piece_g"]:g} г ({piece}вес приблизительный)')
        if type(fields.get('minimum_pieces')) is int and fields['minimum_pieces'] > 1:
            rows.append(f'Минимум {fields["minimum_pieces"]} {unit if unit in {"шт", "уп"} else "шт"}')
    return ''.join(f'<small>{escape(row)}</small>' for row in rows)


def catalog_availability_html(offer):
    status = catalog_availability_observation(offer)
    if not status:
        return ''
    try:
        observed = datetime.fromisoformat(status['observed_at'].replace('Z', '+00:00'))
        if observed.tzinfo is None:
            raise ValueError('catalog_status_timezone_missing')
        time = observed.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M:%S МСК')
    except (AttributeError, KeyError, TypeError, ValueError):
        time = 'время не указано'
    return ('<small>' + escape(status['label']) + '<br>Снимок статуса · ' + escape(time) + '</small>')


def photo_link(offer):
    source = offer['source']
    store = (offer.get('store') or {}).get('id')
    native = offer.get('url') or ''
    if source == 'magnit' and store:
        params = parse_qs(urlsplit(native).query)
        store_type = (offer.get('metrics') or {}).get('catalog_read', {}).get('store_type') or params.get('shopType', ['1'])[0]
        return live_magnit_url(offer['id'], store, SearchRequest(query='Фото'), store_type) or ''
    if source == 'pyaterochka' and store:
        return live_pyaterochka_url(offer['id'], store) or ''
    return native


def publish(runtime, report_id, offers, *, intro=None, batches=()):
    if not offers and not batches:
        return None
    path = Path(runtime).parent / "reports" / (report_id + ".html")
    title = f"Новые скидки от 50% · {len(offers)} предложений"
    if intro is None:
        intro = (f'<!doctype html><html lang="ru"><meta charset="utf-8">'
                 f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>'
                 '<style>body{font:16px/1.5 system-ui;margin:24px}'
                 'td,th{padding:10px;text-align:left;border-bottom:1px solid #8886}small{display:block}</style>'
                 f'<h1>{title}</h1><p>Скидки относительно прежней цены сети. Время наблюдения указано у каждого товара.</p>'
                 '<a href="/wishlist">Желаемое</a> · <a href="/notifications">Уведомления</a>')
    intro = intro.replace('<style>', '<meta name="color-scheme" content="dark"><style>' + REPORT_THEME, 1)
    if batches:
        from collections import Counter, defaultdict
        totals = defaultdict(Counter)
        attempted = set()
        details = defaultdict(list)
        for batch in batches:
            for source in batch.get('sources', []):
                totals[source]
                attempts = [a for a in batch.get('attempts', []) if a['source'] == source]
                if batch.get('queries'):
                    query_count = len(dict.fromkeys(batch['queries']))
                    details[source].append(f'поисковых запросов начато {len(attempts)} из {query_count}')
                failures = sum(bool(a.get('error_code')) or a.get('status') == 'error' for a in attempts)
                if failures:
                    details[source].append(f'запросов с ошибкой {failures}')
                if batch.get('status') == 'error':
                    details[source].append('ошибка при чтении')
            if batch.get('source'):
                attempted.add(batch['source'])
            attempted.update(a['source'] for a in batch.get('attempts', []))
            for source, counts in batch.get('discovery_by_source', {}).items():
                attempted.add(source)
                totals[source].update(counts)
            if batch.get('source'):
                source = batch['source']
                totals[source]
                if 'known_branches' in batch:
                    details[source].append(f"в этом обходе ленты акций прочитаны до конца у {batch.get('completed_promotion_feeds', 0)} из {batch['known_branches']} запланированных филиалов")
        names = {o['source']: (o.get('store') or {}).get('name') for o in offers}
        from .providers import SOURCE_CATALOG
        names.update({s['id']: s['name'] for s in SOURCE_CATALOG})
        items = []
        for source, counts in totals.items():
            note = (f"строк со свежей местной ценой {counts['fresh_local_rows']}, со скидкой от 50% {counts['threshold_rows']}, "
                    f"новых товаров {counts['new']}" if source in attempted else "опрос пропущен")
            note = '. '.join([note, *details[source]])
            items.append(f"<li>{escape(names.get(source) or source)} — {note}</li>")
        intro += '<details><summary>Какие сети проверены за этот проход</summary><ul>' + ''.join(items) + '</ul></details>'
    rows = []
    for index, offer in enumerate(offers, 1):
        from .discounts import checkout_prices
        store = offer['store']
        name = escape(offer['name'])
        url = photo_link(offer)
        product = f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener">{name}</a>' if url.startswith(('https://','http://')) else name
        checked_at = datetime.fromisoformat(offer['observed_at']).astimezone(MOSCOW)
        key = escape(key_of(offer), quote=True)
        quote=checkout_prices(offer,1)
        multi=quote['conditional'] if offer.get('price_basis') not in {'kg', 'liter'} else None
        by_weight = quote.get('weight_conditional')
        condition = 'По карте' if (multi or quote).get('requires_loyalty') else 'Карта не указана'
        unit = price_text(offer, quote['best_unit_rub'], quote) if quote['best_unit_rub'] is not None else 'Цена утратила актуальность'
        percent = quote['best_discount_percent'] if by_weight else offer.get('discount_percent')
        discount = f'−{percent:g}%<small>От {price_text(offer, quote["reference_rub"], quote)}</small>' if percent is not None else '—'
        if quote.get('weighted_rate_unverified'):
            unit = 'Единица старой цены не подтверждена'
            discount = '—'
        else:
            if by_weight:
                minimum = f'{by_weight["minimum_weight_g"] / 1000:g}'.replace('.', ',')
                unit = f'{price_text(offer, by_weight["unit_rub"], quote)}<small>По акции от {minimum} кг</small>'
                if quote['single_unit_rub'] is not None:
                    unit += f'<small>Обычная цена {price_text(offer, quote["single_unit_rub"], quote)}</small>'
            unit += weight_price_html(offer)
        if multi:
            prefix = 'Набор из' if multi['set_only'] else 'От'
            unit+=f'<small>{prefix} {multi["minimum"]} шт. · {multi["minimum_total_rub"]:.2f} ₽ за набор</small>'
            if quote['single_unit_rub'] is not None:
                unit+=f'<small>Одна упаковка {price_text(offer, quote["single_unit_rub"], quote)}</small>'
        rows.append(f'<tr><td><input type="checkbox" disabled data-key="{key}" aria-label="В желаемое · {name}"></td>'
                    f'<td>{index}</td><td>{product}</td><td>{escape(store.get("name") or offer["source"])}'
                    f'<small>{escape(store["address"])}</small></td><td>{unit}</td>'
                    f'<td>{discount}</td>'
                    f'<td>{condition}{catalog_availability_html(offer)}</td><td>{checked_at:%d.%m %H:%M:%S} МСК</td></tr>')
    controls = Path(__file__).with_name('deal_choices.js').read_text()
    html = (intro + '<p role="status" id="choice-status">Загрузка отметок…</p><div style="overflow:auto">'
            f'<table data-report="{escape(report_id, quote=True)}"><thead><tr><th>Хочу</th><th>№</th><th>Товар</th>'
            '<th>Магазин</th><th>Цена и единица</th><th>Скидка сети</th><th>Условия</th><th>Цена получена</th>'
            '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div><script type="module">'
            + controls + '</script></html>')
    if offers:
        Wishlist(runtime).register(report_id, offers, title)
    else:
        html = intro + '<p>Новых подтверждённых скидок от 50% в этом проходе не найдено.</p></html>'
    path.parent.mkdir(exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(html)
    temp.replace(path)
    return '/reports/' + path.name
