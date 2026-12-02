"""Audited local map inventory, separate from live price search results."""
import json
from pathlib import Path


def nearby_inventory(sources=()):
    from .coverage import coverage_inventory
    if not sources:
        from .providers import SOURCE_CATALOG
        sources=SOURCE_CATALOG
    data=coverage_inventory(sources)
    registry = {row.get('source') or row.get('id'): row for row in sources}
    names={row['source']:row['name'] for row in data['chains']}
    data['address_candidates']=[]
    data['coverage_note']=data['note']
    for store in data['stores']:
        source = registry.get(store['source'], {})
        store.setdefault('name',names.get(store['source'],store['source']))
        store.setdefault('evidence_urls',[store['url']] if store.get('url') else [])
        store['network_catalog_status'] = {key: source.get(key) for key in
            ('readiness', 'readiness_label', 'catalog_implemented', 'background_web_supported', 'message', 'observed_at')}
        store['network_catalog_status']['note'] = 'Статус сети; не доказывает цены этого филиала. Смотрите catalog_evidence и свежие предложения со store.id.'
    data['mapped_point_count'] = len(data['stores'])
    return data


def nearby_html():
    from html import escape
    data = nearby_inventory()
    labels = {'headless_selected_store_live_verified':'Работающий каталог в фоне без окон',
              'http_selected_store_live_verified':'Работающее HTTP-чтение выбранного магазина',
              'hidden_web_selected_store_partial_prices':'Скрытый веб: часть цен опубликована',
              'store_not_price_verified':'Точка подтверждена, цены не проверены',
              'edadeal_mapping':'Есть привязка Едадила; свежие предложения — по запросу',
              'unmapped_retail_catalog':'Нет привязки цен этого филиала',
              'captcha_blocked':'Цены закрыты капчей', 'unverified':'Цены филиала не подтверждены'}
    rows=[]
    for row in data['stores']:
        urls=' · '.join(f'<a href="{escape(url,quote=True)}" target="_blank" rel="noopener">Источник {i+1}</a>' for i,url in enumerate(row['evidence_urls']))
        state=('Есть датированный пример цены: '+str(row.get('observed_at')) if row.get('has_dated_price_example') else 'Цены этого филиала не подтверждены')
        rows.append(f'<tr><td>{row["distance_m"]} м</td><td><b>{escape(row["name"])}</b><br>{escape(row["address"] or "Адрес не указан в источнике")}<br>{urls}</td><td>{escape(state)}<small>{escape(row.get("note", ""))}</small></td></tr>')
    candidates=''.join(f'<li>{escape(row["name"])} — {escape(row["address"])}. {escape(row["note"])}</li>' for row in data['address_candidates'])
    return '''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Магазины в трёх километрах</title><style>
body{font:17px/1.5 system-ui;background:#f5f7f2;color:#19382c;max-width:1050px;margin:auto;padding:30px}h1{line-height:1.15}a{color:#22684b}table{border-collapse:collapse;width:100%;background:white}td,th{border-bottom:1px solid #dae3d7;padding:15px;text-align:left;vertical-align:top}td:first-child{white-space:nowrap}small{display:block;color:#68766d;margin-top:8px}p{max-width:850px}@media(max-width:600px){body{padding:14px}td,th{padding:8px;font-size:14px}}</style>
<a href="/">К поиску продуктов</a><h1>Магазины в трёх километрах от дома</h1><p>Выбранная зона. Расстояния по прямой. Каждый пример цены сохраняет свою дату.</p><p>''' + escape(data['coverage_note']) + f'''</p><p>Найдено {len(data['stores'])} точек. Это реестр точек и история проверок; свежие цены запрашиваются отдельно. Статус ниже описывает проверку конкретного филиала, а не всей сети.</p><table><thead><tr><th>До дома</th><th>Магазин и источник</th><th>Что подтверждено</th></tr></thead><tbody>''' + ''.join(rows) + '</tbody></table><h2>Дополнительные адреса с карты</h2><p>Не включены в число точек с рассчитанным расстоянием.</p><ul>' + candidates + '</ul></html>'
