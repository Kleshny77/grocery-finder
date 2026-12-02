"""Reproduce the two-branch acceptance report from saved manifests and SKU traces."""
import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def moscow(stamp):
    if stamp is None:
        return '—'
    return datetime.fromisoformat(stamp).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M:%S')


def fraction(count, total):
    return f'{count:,} / {total:,}'.replace(',', ' ') if total is not None else f'{count} / ?'


def validate_manifest(m):
    total, unique = m['reported_total'], m['unique_skus']
    counts = m['price_states']
    if 'verified_priced_skus' in m and not 0 <= m['verified_priced_skus'] <= counts.get('priced', 0):
        raise ValueError(f"{m['id']} invalid verified price count")
    if sum(counts.values()) != unique or any(count < 0 for count in counts.values()):
        raise ValueError(f"{m['id']} invalid price-state totals")
    if any(not 0 <= m[field] <= unique for field in
           ('availability_observed_skus', 'nutrition_observed_skus', 'missing_category_count')):
        raise ValueError(f"{m['id']} invalid observation totals")
    if total is not None and not 0 <= unique <= total:
        raise ValueError(f"{m['id']} invalid catalogue totals")
    if m['published_catalog_complete'] and (
        unique != total or m['gaps'] or m['duplicate_rows'] or m['source_limited']
        or not m['source_revision'] or not m['reached_tail']
    ):
        raise ValueError(f"{m['id']} inconsistent completeness claim")
    if m['shelf_assortment_complete'] and m['shelf_reference'] == 'independent_reference_missing':
        raise ValueError(f"{m['id']} missing shelf reference")


def render(manifests, journal, basket, baseline):
    by_id = {m['id']:m for m in manifests}
    if len(by_id) != len(manifests):
        raise ValueError('duplicate manifest')
    for m in manifests:
        validate_manifest(m)
    for row in journal:
        if row['snapshot_id'] not in by_id:
            raise ValueError(f"unknown snapshot {row['snapshot_id']}")
        if row.get('stock_inference') and row['state'] == 'not_observed_in_snapshot':
            raise ValueError(f"unobserved SKU {row['sku']} cannot prove stock")
    cases = basket['cases']
    matched = sum(bool(case['matched_two_branches']) for case in cases)
    if matched != basket['with_two_branch_sample']:
        raise ValueError('inconsistent cross-check count')
    branch_ids = {m['store_id'] for m in manifests}
    for case in cases:
        for row in case['matched_two_branches']:
            if set(row['prices_rub']) != branch_ids or any(price <= 0 for price in row['prices_rub'].values()):
                raise ValueError(f"{row['sku']} inconsistent branch prices")
    lines = [
        '# Приёмка глубокого покрытия · два филиала «Магнита»', '',
        'Время в отчёте указано по Москве. Источник данных — сохранённые снимки и журнал артикулов.',
        'Доли ассортимента считаются от числа позиций, объявленного онлайн-каталогом филиала.', '',
        '| Филиал и канал | Начало → конец (МСК) | Уникальные SKU | С ценой | С наблюдением наличия | С КБЖУ | Страницы |',
        '|---|---|---:|---:|---:|---:|---:|',
    ]
    for m in manifests:
        total = m['reported_total']
        lines.append(
            f"| {m['store_id']} · {m['channel']} | {moscow(m['start'])} → {moscow(m['end'])} | "
            f"{fraction(m['unique_skus'], total)} | {fraction(m.get('verified_priced_skus', m['price_states'].get('priced', 0)), total)} | "
            f"{fraction(m['availability_observed_skus'], total)} | {fraction(m['nutrition_observed_skus'], total)} | {m['pages']} |"
        )
    lines += ['', '## Ограничения каждого снимка', '']
    for m in manifests:
        missing = [f"смещение {g['offset']}: {g['received']}/{g['expected']} ({g['reason']})" for g in m['gaps']]
        blockers = ', '.join(missing) or 'пробелов в записанных окнах нет'
        lines += [
            f"- **{m['store_id']}** ({m['id']}). {blockers}. Повторов SKU — {m['duplicate_rows']}. "
            f"Версия каталога — {m['source_revision'] or 'не опубликована'}. "
            f"Дерево категорий получено — {'да' if m['category_tree_observed'] else 'нет'}. "
            f"Полнота онлайн-каталога подтверждена — {'да' if m['published_catalog_complete'] else 'нет'}. "
            f"Полнота полки подтверждена — {'да' if m['shelf_assortment_complete'] else 'нет'}.",
            '  Состояния цен · ' + ', '.join(f'`{kind}` — {count}' for kind, count in sorted(m['price_states'].items())) + '.',
        ]
    lines += ['', '## Контрольные примеры', '',
              f"Одинаковый SKU с сопоставимой ценой в обоих филиалах найден для **{matched} из {len(cases)}** запросов контрольной корзины.",
              '', '| Запрос | Совпадений двух филиалов | Пример |', '|---|---:|---|']
    for case in cases:
        rows = sorted(case['matched_two_branches'], key=lambda row: row['sku'])
        example = '—'
        if rows:
            row = rows[0]
            rates = ', '.join(f'{key} — {value:.2f} ₽' for key, value in sorted(row['prices_rub'].items()))
            example = f"{row['name']} · {row['sku']} · {rates}"
        lines.append(f"| {case['query']} | {len(rows)} | {example} |")
    lines += ['', '### Журнал поиска и снимков', '',
              'Статусы отражают поведение сохранённого прогона. Отсутствие SKU в выдаче не устанавливает остаток на полке.',
              '', '| Филиал | Запрос | SKU | Товар | Состояние снимка | Состояние поиска | Время снимка (МСК) |',
              '|---|---|---|---|---|---|---|']
    for row in sorted(journal, key=lambda x: (by_id[x['snapshot_id']]['store_id'], x['query'], x['sku'])):
        lines.append(
            f"| {by_id[row['snapshot_id']]['store_id']} | {row['query']} | {row['sku']} | {row.get('name') or '—'} | "
            f"`{row['state']}` | `{row.get('search_result', 'unknown')}` | {moscow(row.get('observed_at'))} |"
        )
    lines += ['', f"## Исходный аудит филиалов, {moscow(baseline['measured_at'])} МСК", '',
              '| Зона | Цена с датой / обязательные филиалы | Цена за последние 24 ч / обязательные филиалы |',
              '|---|---:|---:|']
    for zone, data in sorted(baseline['zones'].items()):
        total = data['mandatory_branches']
        lines.append(f"| {zone} | {fraction(data['branches_with_dated_price'], total)} | "
                     f"{fraction(data['branches_with_price_last_24h'], total)} |")
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence_dir', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    names = ('primary-final-manifest.json', 'secondary-final-manifest.json', 'final-sku-traces.json',
             'basket-two-branch-crosscheck.json', 'baseline-v1.json')
    raw = [(args.evidence_dir / name).read_bytes() for name in names]
    primary, secondary, journal, basket, baseline = map(json.loads, raw)
    report = render([primary, secondary], journal, basket, baseline)
    inputs = '\n'.join(f'- [{name}]({name}) · `{hashlib.sha256(data).hexdigest()}`' for name, data in zip(names, raw))
    args.output.write_bytes((report + '\n## Входные файлы и SHA-256\n\n' + inputs + '\n').encode('utf-8'))


if __name__ == '__main__':
    main()
