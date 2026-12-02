"""Publish selectable watch results at a stable local report URL."""
from datetime import datetime
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, urlsplit

from .models import SearchRequest
from .product_links import live_magnit_url, live_pyaterochka_url

from .wishlist import Wishlist, key_of

MOSCOW = ZoneInfo("Europe/Moscow")
REPORT_THEME = (
    ':root{color-scheme:only dark;background:#151b19;color:#edf3ef;accent-color:#8fdbb2}'
    'a{color:#9bcaff}a:visited{color:#cbb8f8}'
    ':focus-visible{outline:2px solid #8fdbb2;outline-offset:2px}'
)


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
        multi=quote['conditional']
        condition = 'По карте' if (multi or quote).get('requires_loyalty') else 'Карта не указана'
        unit = f'{quote["best_unit_rub"]:.2f} ₽' if quote['best_unit_rub'] is not None else 'Цена утратила актуальность'
        if multi:
            prefix = 'Набор из' if multi['set_only'] else 'От'
            unit+=f'<small>{prefix} {multi["minimum"]} шт. · {multi["minimum_total_rub"]:.2f} ₽ за набор</small>'
            if quote['single_unit_rub'] is not None:
                unit+=f'<small>Одна упаковка {quote["single_unit_rub"]:.2f} ₽</small>'
        rows.append(f'<tr><td><input type="checkbox" disabled data-key="{key}" aria-label="В желаемое · {name}"></td>'
                    f'<td>{index}</td><td>{product}</td><td>{escape(store.get("name") or offer["source"])}'
                    f'<small>{escape(store["address"])}</small></td><td>{unit}</td>'
                    f'<td>−{offer["discount_percent"]:g}%<small>От {quote["reference_rub"]:.2f} ₽</small></td>'
                    f'<td>{condition}</td><td>{checked_at:%d.%m %H:%M:%S} МСК</td></tr>')
    controls = Path(__file__).with_name('deal_choices.js').read_text()
    html = (intro + '<p role="status" id="choice-status">Загрузка отметок…</p><div style="overflow:auto">'
            f'<table data-report="{escape(report_id, quote=True)}"><thead><tr><th>Хочу</th><th>№</th><th>Товар</th>'
            '<th>Магазин</th><th>Упаковка</th><th>Скидка сети</th><th>Условия</th><th>Цена получена</th>'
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
