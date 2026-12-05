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


PROVEN_PRODUCT_FIELDS = {
    'price':'Сопоставимая цена',
    'availability':'Наблюдаемое наличие в каталоге',
    'nutrition':'Полное КБЖУ',
    'exact_name':'Точное название варианта',
    'working_photo':'Рабочее фото',
    'complete_card':'Все пять полей',
}


def proven_product_fields(manifest):
    declared = manifest.get('field_coverage')
    if declared is None:
        return None
    size = count(manifest['unique_skus'])

    def measure(entry):
        if not isinstance(entry,dict) or count(entry.get('total')) != size:
            raise ValueError('inconsistent_field_coverage_total')
        confirmed = count(entry.get('confirmed'))
        if confirmed > size:
            raise ValueError('inconsistent_field_coverage_count')
        return {'confirmed':confirmed,'total':size}

    def nutrition(entry):
        result = measure(entry)
        bases = entry.get('bases')
        if not isinstance(bases,dict) or bases.keys() != {'100g','100ml'}:
            raise ValueError('invalid_field_nutrition_bases')
        result['bases'] = {basis:count(bases[basis]) for basis in ('100g','100ml')}
        if sum(result['bases'].values()) != result['confirmed']:
            raise ValueError('inconsistent_field_nutrition_bases')
        return result

    def complete_card_matches(fields):
        complete = fields['complete_card']['confirmed']
        measurements = [entry['confirmed'] for name, entry in fields.items() if name != 'complete_card']
        minimum = max(0, sum(measurements) - (len(measurements) - 1) * size)
        if not minimum <= complete <= min(measurements):
            raise ValueError('inconsistent_field_complete_card_count')

    if not isinstance(declared,dict):
        raise ValueError('invalid_field_coverage')
    fields = {field:measure(declared.get(field)) for field in PROVEN_PRODUCT_FIELDS}
    fields['nutrition'] = nutrition(declared['nutrition'])
    complete_card_matches(fields)
    if (reconciled := manifest.get('nutrition_evidence')) is not None:
        fields['nutrition'] = nutrition(reconciled)
        fields['complete_card'] = measure(reconciled.get('complete_card'))
        complete_card_matches(fields)
    return fields


def product_fields_lines(manifest):
    fields = proven_product_fields(manifest)
    if fields is None:
        return ['- Счётчики точного варианта, фото и полного КБЖУ для этого снимка отсутствуют.']
    lines = []
    for field, label in PROVEN_PRODUCT_FIELDS.items():
        measurement = fields[field]
        line = f"- {label} · {ratio(measurement['confirmed'], measurement['total'])}."
        if field == 'nutrition':
            bases = measurement['bases']
            line += f" На 100 г — {bases['100g']}, на 100 мл — {bases['100ml']}."
        lines.append(line)
    return lines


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
        or m.get('reported_totals') != [total] or m.get('level') != 'published_catalog_complete'
    ):
        raise ValueError(f"{m['id']} inconsistent completeness claim")
    if m['shelf_assortment_complete']:
        raise ValueError(f"{m['id']} shelf reconciliation is not supported by this manifest")
    proven_product_fields(m)


def verify_evidence(manifests, journal, basket):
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
    return by_id, matched


def render(manifests, journal, basket, baseline):
    by_id, matched = verify_evidence(manifests, journal, basket)
    cases = basket['cases']
    lines = [
        '# Приёмка глубокого покрытия · два филиала «Магнита»', '',
        'Время в отчёте указано по Москве. Источник данных — сохранённые снимки и журнал артикулов.',
        'В таблице знаменатель берётся из каталога филиала. В проверке полей знаменатель равен числу прочитанных SKU.', '',
        '| Филиал и канал | Начало → конец (МСК) | Уникальные SKU | С сопоставимой ценой | С наблюдением наличия | С данными КБЖУ в ленте | Страницы |',
        '|---|---|---:|---:|---:|---:|---:|',
    ]
    for m in manifests:
        total = m['reported_total']
        verified = m.get('verified_priced_skus')
        prices = fraction(verified, total) if verified is not None else 'не измерено'
        lines.append(
            f"| {m['store_id']} · {m['channel']} | {moscow(m['start'])} → {moscow(m['end'])} | "
            f"{fraction(m['unique_skus'], total)} | {prices} | "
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
        lines.extend(product_fields_lines(m))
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


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError('invalid_export_count')
    return value


def ratio(numerator, denominator):
    return fraction(count(numerator), count(denominator) if denominator is not None else None)


def indicator(value):
    if type(value) is not bool:
        raise ValueError('invalid_export_flag')
    return 'да' if value else 'нет'


def render_shared(manifests, journal, basket, baseline):
    """Project acceptance evidence onto counts, times, enums and report-local aliases."""
    _, matched = verify_evidence(manifests, journal, basket)
    branches = {}
    channels = {}
    channel_names = {'magnit_in_store':'В магазине (Магнит)', 'direct':'Прямой каталог',
                     'address_catalog':'Адресная витрина', 'online_pickup':'Самовывоз',
                     'delivery':'Доставка', 'edadeal':'Опубликованные акции Edadeal'}
    gap_names = {'source_short_page':'короткая страница источника', 'not_requested':'страница не запрошена'}
    lines = ['# Сводка приёмки покрытия каталога', '',
             'Время указано по Москве. Номера филиалов, каналов и категорий действуют в пределах этого отчёта.', '',
             'В сводке ассортимента знаменатель берётся из каталога филиала. В проверке полей он равен числу прочитанных SKU.', '',
             f"Контрольные запросы с сопоставимыми ценами в обоих филиалах: **{ratio(matched, len(basket['cases']))}**.",
             f"Наблюдений в журнале: **{len(journal)}**.", '']
    for index, m in enumerate(manifests, 1):
        branch = branches.setdefault((m.get('source'), m['store_id']), len(branches)+1)
        channel = channels.setdefault(m['channel'], len(channels)+1)
        name = channel_names.get(m['channel'], 'иной канал')
        total = m['reported_total']
        lines += [f'## Снимок {index} · филиал {branch} · канал {channel} ({name})', '',
                  f"- Чтение: {moscow(m['start'])} → {moscow(m['end'])} МСК.",
                  f"- SKU: {ratio(m['unique_skus'], total)}, страниц: {count(m['pages'])}, повторов: {count(m['duplicate_rows'])}.",
                  f"- С сопоставимой ценой: {ratio(m['verified_priced_skus'], total) if 'verified_priced_skus' in m else 'не измерено'}.",
                  f"- С наблюдением наличия: {ratio(m['availability_observed_skus'], total)}. "
                  f"С данными КБЖУ в ленте: {ratio(m['nutrition_observed_skus'], total)}.",
                  f"- SKU без категории в ленте: {count(m['missing_category_count'])}. "
                  f"Дерево категорий получено: {indicator(m['category_tree_observed'])}.",
                  f"- Есть ревизия источника: {indicator(bool(m['source_revision']))}. "
                  f"Отмечено ограничение источника: {indicator(m['source_limited'])}.",
                  f"- Полнота опубликованного каталога подтверждена: {indicator(m['published_catalog_complete'])}. "
                  f"Полнота полки подтверждена: {indicator(m['shelf_assortment_complete'])}.", '']
        for gap in m['gaps']:
            reason = gap_names.get(gap['reason'], 'иная причина')
            lines.append(f"- Пропуск на смещении {count(gap['offset'])}: {ratio(gap['received'], gap['expected'])} ({reason}).")
        for category_index, category in enumerate(m.get('categories', []), 1):
            lines.append(f"- Категория {category_index}: {ratio(category['observed_unique_skus'], category['expected'])}.")
        lines.extend(product_fields_lines(m))
        details = m.get('detail_observations') or {}
        if details.get('attempted_skus'):
            lines += [
                f"- Карточки с категориями: {ratio(details['category_observed_skus'], details['attempted_skus'])}.",
                f"- Карточки с полным КБЖУ: {ratio(details['full_kbju_skus'], details['attempted_skus'])}.",
            ]
            if (missing := details.get('category_missing_after_enrichment_skus')) is not None:
                lines.append(f"- SKU без категории после чтения карточек: {count(missing)}.")
            if (conflicts := details.get('unresolved_conflict_skus')) is not None:
                lines.append(
                    f"- SKU с открытыми расхождениями: {count(conflicts)}. "
                    f"По категориям: {count(details['unresolved_category_conflict_skus'])}. "
                    f"По КБЖУ: {count(details['unresolved_nutrition_conflict_skus'])}. "
                    f"Полный КБЖУ без открытых расхождений: "
                    f"{ratio(details['full_kbju_without_conflicts_skus'], details['attempted_skus'])}."
                )
        for field, label in (('price', 'Цена'), ('stock', 'Наличие')):
            freshness = (m.get('freshness') or {}).get(field)
            if freshness is not None:
                lines.append(f"- {label}, свежих наблюдений: {ratio(freshness['fresh'], m['unique_skus'])}.")
        lines.append('')
    lines += [f"## Исходный аудит филиалов, {moscow(baseline['measured_at'])} МСК", '']
    for index, (_, data) in enumerate(sorted(baseline['zones'].items()), 1):
        total = data['mandatory_branches']
        lines.append(f"- Зона {index}: с датированной ценой {ratio(data['branches_with_dated_price'], total)}, "
                     f"с ценой за последние 24 ч {ratio(data['branches_with_price_last_24h'], total)}.")
    return '\n'.join(lines).rstrip() + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence_dir', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--shareable', action='store_true', help='omit raw identifiers, text, file links and input digests')
    args = parser.parse_args()
    names = ('primary-final-manifest.json', 'secondary-final-manifest.json', 'final-sku-traces.json',
             'basket-two-branch-crosscheck.json', 'baseline-v1.json')
    raw = [(args.evidence_dir / name).read_bytes() for name in names]
    primary, secondary, journal, basket, baseline = map(json.loads, raw)
    if args.shareable:
        args.output.write_text(render_shared([primary, secondary], journal, basket, baseline), encoding='utf-8')
        return
    report = render([primary, secondary], journal, basket, baseline)
    inputs = '\n'.join(f'- [{name}]({name}) · `{hashlib.sha256(data).hexdigest()}`' for name, data in zip(names, raw))
    args.output.write_bytes((report + '\n## Входные файлы и SHA-256\n\n' + inputs + '\n').encode('utf-8'))


if __name__ == '__main__':
    main()
