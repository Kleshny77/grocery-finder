"""Read exact public product metadata for an archived Dixy branch sample."""

import argparse
import asyncio
from collections import Counter
from contextlib import closing
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
import time

import httpx

from grocery.catalog_fields import catalog_field_coverage
from grocery.catalog_progress import card_observed_time, pass_key
from grocery.deep_catalog import kbju_complete, snapshot_photo_working
from grocery.dixy_detail_fields import dixy_public_fields, preferred_nutrition
from grocery.dixy_field_store import DixyProductFields, current_field, photo_matches_candidates, product_key
from grocery.dixy_progress import (ANCHOR_SCOPE, PRICE_CONTEXT, address_field_anchors, addressed_pass,
                                   distinct_photo_keys, exact_nutrition)
from grocery.market import canonical_text
from grocery.models import now
from grocery.normalize import amount_from_name
from grocery.product_media import image_url, verify_photo
from grocery.transport import Transport


SOURCE = 'dixy'
CHANNEL = 'dixy_http_store'
REPORT_SCOPE = 'public_fields_on_archived_branch_articles'
MAX_HTML_BYTES = 2 * 1024 * 1024
REQUEST_INTERVAL = 1.0


def sample_fingerprint(context, address, anchors):
    payload = json.dumps([context, address, anchors], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def load_sample(runtime, store_id, query, channel=CHANNEL):
    database = (runtime / 'catalog-progress.sqlite3').as_uri()
    with closing(sqlite3.connect(f'{database}?mode=ro', uri=True)) as db:
        saved = db.execute('SELECT data FROM passes WHERE key=?',
                           (pass_key(SOURCE, store_id, channel, query),)).fetchone()
    if saved is None:
        raise ValueError('Адресный проход «Дикси» для этого филиала и запроса не найден.')
    row = json.loads(saved[0])
    store = row['store']
    if (not addressed_pass(row) or row.get('channel') != channel
            or row.get('query') != query or str(store.get('id')) != store_id or not store.get('address')):
        raise ValueError('Архив не подтверждает контекст выбранного филиала.')
    anchors = address_field_anchors(row)
    if not anchors:
        raise ValueError('В проходе нет точных адресных карточек с публичными ссылками.')

    context = {'source': SOURCE, 'branch_id': store_id, 'channel': channel, 'query': query,
               'anchor_day': row['day'], 'anchor_scope': ANCHOR_SCOPE, 'network_index_candidates': row['total'],
               'network_index_candidates_read': len(set(row['ids'])), 'anchor_skus': len(anchors)}
    address = store['address']
    context['anchor_fingerprint'] = sample_fingerprint(context,address,anchors)
    return context, anchors, address


def identity(sku, anchor):
    return {'article': sku, 'product_id': anchor['product_id'], 'source_url': anchor['url']}


def observations_match(anchors, observations):
    if not isinstance(observations, dict) or observations.keys() - anchors.keys():
        return False
    for sku, fields in observations.items():
        anchor = anchors[sku]
        if not isinstance(fields, dict) or fields.get('identity') != identity(sku, anchor):
            return False
        stamp = card_observed_time(fields.get('observed_at'))
        earliest = max(card_observed_time(anchor.get(key)) or 0
                       for key in ('price_observed_at','address_observed_at'))
        if stamp is None or stamp < earliest:
            return False
        if fields.get('status') == 'verified' or fields.get('exact_name_source') == 'address_card':
            title = fields.get('exact_name')
            if (not isinstance(title, str) or canonical_text(title) != canonical_text(anchor['title'])
                    or amount_from_name(title) != amount_from_name(anchor['title'])):
                return False
            if (fields.get('exact_name_source') == 'address_card'
                    and fields.get('exact_name_observed_at') != anchor.get('address_observed_at')):
                return False
        photo = fields.get('photo')
        if photo is not None:
            checked = card_observed_time(photo.get('checked_at')) if isinstance(photo, dict) else None
            if checked is None or checked < stamp:
                return False
            if (photo.get('state') == 'working' and fields.get('status') != 'verified'
                    and photo.get('url') not in anchor.get('address_photo_candidates',[])):
                return False
        if 'pending_photos' in fields:
            candidates = fields['pending_photos']
            if (fields.get('pending') is not True or not isinstance(candidates,list)
                    or not 1 <= len(candidates) <= 2 or any(not image_url(SOURCE,url) for url in candidates)):
                return False
            if (fields.get('status') != 'verified'
                    and any(url not in anchor.get('address_photo_candidates',[]) for url in candidates)):
                return False
    return True


def resume_observations(path, context, anchors, address, read_at):
    previous = json.loads(path.read_text(encoding='utf-8'))
    old_context = previous.get('context') if isinstance(previous,dict) else None
    if not isinstance(old_context,dict) or previous.get('scope') != REPORT_SCOPE:
        raise ValueError('Предыдущий отчёт не относится к адресному аудиту «Дикси».')
    scope = ('source','branch_id','channel','query','anchor_scope')
    if any(old_context.get(key) != context[key] for key in scope):
        raise ValueError('Предыдущий отчёт относится к другому филиалу, каналу или запросу «Дикси».')
    last_run = previous.get('last_run')
    if isinstance(last_run,dict) and last_run.get('status') == 'source_restricted':
        raise ValueError('Источник ограничил предыдущий проход. Продолжение по этому отчёту недоступно.')
    old_anchors = previous.get('anchors')
    old_observations = previous.get('observations')
    fields = {key:value for key,value in old_context.items() if key != 'anchor_fingerprint'}
    if (not isinstance(old_anchors,dict)
            or old_context.get('anchor_fingerprint') != sample_fingerprint(fields,address,old_anchors)
            or not observations_match(old_anchors,old_observations)):
        raise ValueError('Предыдущий отчёт не подтверждает сохранённые адресные карточки «Дикси».')
    return {sku:observation for sku,observation in old_observations.items()
            if old_anchors[sku] == anchors.get(sku)
            and current_field(observation['observed_at'],read_at) is not None
            and (observation.get('status') == 'verified' or snapshot_photo_working(SOURCE,observation.get('photo')))}


def reusable_fields(runtime, anchors, observed, read_at):
    keys = {sku:product_key(sku,anchor['product_id'],anchor['title'],anchor['url'])
            for sku,anchor in anchors.items()}
    matches = DixyProductFields(runtime).lookup_observations((key for key in keys.values() if key),read_at)
    photos = {sku:matches[key][1] for sku,key in keys.items() if key in matches
              and photo_matches_candidates(matches[key][1],anchors[sku].get('address_photo_candidates'))}
    reused = {}
    for sku in distinct_photo_keys(photos) - observed.keys():
        label, stamp = exact_nutrition(anchors[sku],matches[keys[sku]][0],read_at)
        if kbju_complete(label):
            reused[sku] = {'nutrition':label, 'nutrition_observed_at':stamp, 'photo':photos[sku]}
    return dict(sorted(reused.items()))


def checkpoint(path, report, anchors):
    items = {sku:fields for sku,fields in report['observations'].items() if sku in anchors}
    reused = {sku:fields for sku,fields in report.get('reused_fields',{}).items() if sku in anchors}
    labels = {}
    for sku, anchor in anchors.items():
        row = items.get(sku,{})
        label = row.get('nutrition') if row.get('status') == 'verified' else None
        label = reused[sku]['nutrition'] if sku in reused else preferred_nutrition(label,anchor.get('address_nutrition'))
        if kbju_complete(label):
            labels[sku] = label['basis']
    photos = {sku:row['photo'] for sku,row in {**reused,**items}.items()
              if snapshot_photo_working(SOURCE,row.get('photo'))
              and photo_matches_candidates(row['photo'],anchors[sku].get('address_photo_candidates'))}
    report['catalog_fields'] = catalog_field_coverage(
        anchors, price={sku for sku, anchor in anchors.items() if 'price_observed_at' in anchor},
        exact_name=anchors, nutrition=labels,
        working_photo=distinct_photo_keys(photos),
    )
    report['public_detail_status'] = dict(Counter(row['status'] for row in items.values()))
    report['unresolved_variant_articles'] = len(report['anchors'])-len(anchors)
    report['public_details_pending'] = (len(anchors) - len(items) - len(reused)
                                        + sum(row.get('pending', False) for row in items.values()))
    report['updated_at'] = now()
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            json.dump(report, out, ensure_ascii=False, indent=2)
            out.write('\n')
            out.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


async def read_public_card(http, url):
    async with http.stream('GET', url, follow_redirects=False, headers={'Accept': 'text/html'}) as response:
        code = response.status_code
        if code in (401, 403, 407, 429) or 500 <= code or 'retry-after' in response.headers:
            raise httpx.HTTPStatusError('Dixy public card read stopped', request=response.request, response=response)
        if code in (404, 410):
            return 'public_page_missing', None
        if code != 200 or response.headers.get('content-type', '').partition(';')[0].strip().lower() != 'text/html':
            return 'public_page_unverified', None
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=65536):
            if len(body) + len(chunk) > MAX_HTML_BYTES:
                return 'public_page_unverified', None
            body.extend(chunk)
        return 'public_page_read', body.decode(response.encoding or 'utf-8', errors='replace')


def card_fields(sku, anchor, status, html):
    if html is None:
        fields = {'status':status, 'observed_at':now()}
    else:
        fields = dixy_public_fields(html, article=sku, product_id=anchor['product_id'],
                                   title=anchor['title'], observed_at=now())
    if fields['status'] != 'verified' and anchor.get('address_observed_at'):
        fields.update(exact_name=anchor['title'], exact_name_source='address_card',
                      exact_name_observed_at=anchor['address_observed_at'])
    candidates = list(dict.fromkeys(fields.pop('photo_candidates', [])
                                    + anchor.get('address_photo_candidates', [])))[:2]
    fields['identity'] = identity(sku, anchor)
    if candidates:
        fields.update(pending=True, pending_photos=candidates)
    return fields


async def inspect(http, path, report, anchors, max_cards, seconds):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    next_request = loop.time()
    requests = 0

    async def request(fetch, *args):
        nonlocal next_request, requests
        async with asyncio.timeout_at(deadline):
            await asyncio.sleep(max(0, next_request - loop.time()))
            requests += 1
            next_request = loop.time() + REQUEST_INTERVAL
            return await fetch(http, *args)

    items = report['observations']
    reused = report.get('reused_fields',{})
    pending = [sku for sku in anchors if sku not in reused and (sku not in items or items[sku].get('pending'))]
    status = 'card_limit' if len(pending) > max_cards else 'complete_sample'
    stop_code = None
    for sku in pending[:max_cards]:
        anchor = anchors[sku]
        try:
            fields = items.get(sku, {})
            if not fields.get('pending_photos'):
                result_status, html = await request(read_public_card, anchor['url'])
                items[sku] = fields = card_fields(sku, anchor, result_status, html)
                checkpoint(path, report, anchors)
            while candidates := fields.get('pending_photos'):
                fields['photo'] = await request(verify_photo, SOURCE, candidates[0])
                if fields['photo']['state'] == 'working' or len(candidates) == 1:
                    fields.pop('pending')
                    fields.pop('pending_photos')
                else:
                    fields['pending_photos'] = candidates[1:]
                checkpoint(path, report, anchors)
        except httpx.HTTPStatusError as failure:
            stop_code = failure.response.status_code
            restricted = stop_code in (401, 403, 407, 429) or 'retry-after' in failure.response.headers
            status = 'source_restricted' if restricted else 'source_error'
            break
        except (TimeoutError, httpx.RequestError):
            status = 'time_limit' if loop.time() >= deadline else 'source_error'
            break
    report['last_run'] = {'status': status, 'requests': requests, 'http_status': stop_code}
    checkpoint(path, report, anchors)


async def run(args):
    context, anchors, address = load_sample(args.runtime, args.store, args.query, getattr(args,'channel',CHANNEL))
    exact = {sku:anchor for sku,anchor in anchors.items()
             if product_key(sku,anchor['product_id'],anchor['title'],anchor['url'])}
    path = args.report
    destination = getattr(args,'publish_to',None)
    seed = getattr(args,'resume_from',None)
    if path.is_relative_to(args.runtime):
        raise ValueError('Сохраняйте измерение за пределами исходного архива SQLite.')
    with path.with_suffix(path.suffix + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            if seed is not None:
                raise ValueError('Для продолжения из предыдущего отчёта укажите новый выходной файл.')
            report = json.loads(path.read_text(encoding='utf-8'))
            if (report.get('scope') != REPORT_SCOPE or report.get('context') != context
                    or report.get('anchors') != anchors):
                raise ValueError('Выходной отчёт относится к другому проходу «Дикси».')
            if not observations_match(anchors, report.get('observations')):
                raise ValueError('Наблюдения в отчёте расходятся с сохранёнными артикулами.')
            if destination:
                published = DixyProductFields(destination).publish(anchors,report['observations'])
                return {'published':published, 'context':context}
            if report.get('last_run', {}).get('status') == 'source_restricted':
                raise ValueError('Источник ограничил этот проход. Сохранённое измерение оставлено без изменений.')
        else:
            if destination:
                raise ValueError('Сначала нужен сохранённый отчёт проверки полей «Дикси».')
            report = {'scope': REPORT_SCOPE, 'context': context, 'anchors': anchors, 'observations': {},
                      'price_is_archived': True, 'branch_catalog_total_known': False, 'shelf_reference': 'missing'}
            if seed is not None:
                report['observations'] = resume_observations(seed,context,exact,address,time.time())
                report['resumed_observations'] = len(report['observations'])
        if getattr(args,'reuse_verified',False) or 'reused_fields' in report:
            report['reused_fields'] = reusable_fields(args.runtime,exact,report['observations'],time.time())
        transport = Transport(args.runtime)
        try:
            await inspect(transport.http, path, report, exact, args.max_cards, args.seconds)
        finally:
            await transport.close()
    result = {key: report[key] for key in ('context', 'catalog_fields', 'public_detail_status',
                                          'public_details_pending', 'last_run','unresolved_variant_articles')}
    if 'reused_fields' in report:
        result['reused_fields'] = len(report['reused_fields'])
    if 'resumed_observations' in report:
        result['resumed_observations'] = report['resumed_observations']
    return result


def main():
    parser = argparse.ArgumentParser(description='КБЖУ и фото точных артикулов архивного прохода «Дикси».')
    parser.add_argument('--runtime', type=Path, required=True, help='Архив с catalog-progress.sqlite3, только чтение.')
    parser.add_argument('--store', required=True)
    parser.add_argument('--channel', choices=PRICE_CONTEXT, default=CHANNEL, help='Канал сохранённого адресного прохода.')
    parser.add_argument('--query', required=True)
    parser.add_argument('--report', type=Path, required=True, help='Отдельный JSON, используется для продолжения.')
    parser.add_argument('--max-cards', type=int, default=8, choices=range(1, 21), metavar='1..20')
    parser.add_argument('--seconds', type=int, default=45, choices=range(10, 91), metavar='10..90')
    parser.add_argument('--reuse-verified', action='store_true',
                        help='Пропустить карточки с проверенными КБЖУ и фото в этом архиве.')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--resume-from', type=Path, help='Взять доказательства неизменившихся карточек из предыдущего отчёта.')
    modes.add_argument('--publish-to', type=Path, help='Перенести проверенные поля из готового отчёта. Без запросов в магазин.')
    args = parser.parse_args()
    args.runtime = args.runtime.expanduser().resolve()
    args.report = args.report.expanduser().resolve()
    if args.publish_to:
        args.publish_to = args.publish_to.expanduser().resolve()
    if args.resume_from:
        args.resume_from = args.resume_from.expanduser().resolve()
    try:
        result = asyncio.run(run(args))
    except (OSError, sqlite3.Error, ValueError) as failure:
        parser.exit(1, f'{failure}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
