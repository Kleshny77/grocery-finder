"""Read exact public product metadata for an archived Dixy branch sample."""

import argparse
import asyncio
from collections import Counter
from contextlib import closing
import fcntl
import hashlib
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from urllib.parse import urljoin, urlsplit

import httpx

from grocery.catalog_fields import catalog_field_coverage
from grocery.catalog_progress import card_observed_time, pass_key
from grocery.deep_catalog import kbju_complete, snapshot_photo_working
from grocery.dixy import BASE, article_code, dixy_article_anchor, linked_article, same_address
from grocery.dixy_detail_fields import dixy_photo_urls, dixy_public_fields, preferred_nutrition
from grocery.market import canonical_text
from grocery.models import now
from grocery.normalize import amount_from_name
from grocery.product_media import verify_photo
from grocery.transport import Transport


SOURCE = 'dixy'
CHANNEL = 'dixy_http_store'
PRICE_CONTEXT = {
    'dixy_http_store':('direct','dixy_http_address_card'),
    'dixy_web_store':('dixy_web_store','native_store_directory_and_product_address'),
}
ANCHOR_SCOPE = 'network_index_then_store_article_prices'
REPORT_SCOPE = 'public_fields_on_archived_branch_articles'
MAX_HTML_BYTES = 2 * 1024 * 1024
REQUEST_INTERVAL = 1.0


def load_sample(runtime, store_id, query, channel=CHANNEL):
    database = (runtime / 'catalog-progress.sqlite3').as_uri()
    with closing(sqlite3.connect(f'{database}?mode=ro', uri=True)) as db:
        saved = db.execute('SELECT data FROM passes WHERE key=?',
                           (pass_key(SOURCE, store_id, channel, query),)).fetchone()
    if saved is None:
        raise ValueError('Адресный проход «Дикси» для этого филиала и запроса не найден.')
    row = json.loads(saved[0])
    store = row['store']
    if (row.get('source') != SOURCE or row.get('channel') != channel or row.get('scope') != ANCHOR_SCOPE
            or row.get('query') != query or str(store.get('id')) != store_id or not store.get('address')):
        raise ValueError('Архив не подтверждает контекст выбранного филиала.')

    anchors = {}
    indexed = set(row['ids'])
    for article, evidence in sorted(row.get('sku_prices', {}).items()):
        price = evidence.get('price_rub')
        if (article not in indexed or (evidence.get('sales_channel'), evidence.get('price_context_method')) != PRICE_CONTEXT[channel]
                or evidence.get('price_basis') != 'package'
                or evidence.get('price_audience') != 'public' or type(price) not in (int, float)
                or not isfinite(price) or price <= 0 or card_observed_time(evidence.get('observed_at')) is None
                or not re.fullmatch(r'[0-9]+', str(evidence.get('id', '')))
                or not isinstance(evidence.get('name'), str) or not evidence['name'].strip()
                or linked_article(evidence) != article_code(article)):
            continue
        url = urlsplit(urljoin(BASE, evidence['url']))._replace(query='', fragment='').geturl()
        anchors[article] = {'product_id': str(evidence['id']), 'title': evidence['name'], 'url': url,
                            'price_rub': price, 'price_observed_at': evidence['observed_at']}
    for article, evidence in row.get('sku_card_observations', {}).items():
        if article not in indexed or not isinstance(evidence,dict):
            continue
        title, product_id = evidence.get('exact_name'), evidence.get('product_id')
        stamp = card_observed_time(evidence.get('observed_at'))
        if (stamp is None or evidence.get('sku') != article or evidence.get('store_id') != store_id
                or not same_address(evidence.get('store_address'),store['address'])
                or not dixy_article_anchor({'id':article, 'name':title})
                or not isinstance(product_id,str) or not re.fullmatch(r'[1-9][0-9]*',product_id)
                or linked_article(evidence) != article_code(article)):
            continue
        url = urlsplit(urljoin(BASE,evidence['url']))._replace(query='',fragment='').geturl()
        anchor = anchors.setdefault(article, {'product_id':product_id, 'title':title, 'url':url})
        if (anchor['product_id'] != product_id or anchor['url'] != url
                or canonical_text(anchor['title']) != canonical_text(title)
                or amount_from_name(anchor['title']) != amount_from_name(title)):
            continue
        anchor['address_observed_at'] = evidence['observed_at']
        photos = evidence.get('photo_candidates')
        if isinstance(photos,list):
            candidates = dixy_photo_urls({'previews':[{'src':url} for url in photos]})[:2]
            if candidates:
                anchor['address_photo_candidates'] = candidates
        if kbju_complete(evidence.get('nutrition')):
            anchor['address_nutrition'] = evidence['nutrition']
    if not anchors:
        raise ValueError('В проходе нет точных адресных карточек с публичными ссылками.')

    anchors = dict(sorted(anchors.items()))
    context = {'source': SOURCE, 'branch_id': store_id, 'channel': channel, 'query': query,
               'anchor_day': row['day'], 'anchor_scope': ANCHOR_SCOPE, 'network_index_candidates': row['total'],
               'network_index_candidates_read': len(indexed), 'anchor_skus': len(anchors)}
    payload = json.dumps([context, store['address'], anchors], sort_keys=True, ensure_ascii=False)
    context['anchor_fingerprint'] = hashlib.sha256(payload.encode()).hexdigest()
    return context, anchors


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
    return True


def checkpoint(path, report, anchors):
    items = report['observations']
    labels = {}
    for sku, anchor in anchors.items():
        row = items.get(sku,{})
        label = row.get('nutrition') if row.get('status') == 'verified' else None
        label = preferred_nutrition(label,anchor.get('address_nutrition'))
        if kbju_complete(label):
            labels[sku] = label['basis']
    report['catalog_fields'] = catalog_field_coverage(
        anchors, price={sku for sku, anchor in anchors.items() if 'price_observed_at' in anchor},
        exact_name=anchors, nutrition=labels,
        working_photo={sku for sku, row in items.items()
                       if snapshot_photo_working(SOURCE, row.get('photo'))},
    )
    report['public_detail_status'] = dict(Counter(row['status'] for row in items.values()))
    report['public_details_pending'] = len(anchors) - len(items) + sum(row.get('pending', False) for row in items.values())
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
    pending = [sku for sku in anchors if sku not in items or items[sku].get('pending')]
    status = 'card_limit' if len(pending) > max_cards else 'complete_sample'
    stop_code = None
    for sku in pending[:max_cards]:
        anchor = anchors[sku]
        try:
            result_status, html = await request(read_public_card, anchor['url'])
            if html is None:
                fields = {'status':result_status, 'observed_at':now()}
            else:
                fields = dixy_public_fields(html, article=sku, product_id=anchor['product_id'],
                                           title=anchor['title'], observed_at=now())
            if fields['status'] != 'verified' and anchor.get('address_observed_at'):
                fields.update(exact_name=anchor['title'], exact_name_source='address_card',
                              exact_name_observed_at=anchor['address_observed_at'])
            candidates = list(dict.fromkeys(fields.pop('photo_candidates', [])
                                            + anchor.get('address_photo_candidates', [])))[:2]
            fields['identity'] = identity(sku, anchor)
            items[sku] = fields
            if candidates:
                fields['pending'] = True
                for url in candidates:
                    fields['photo'] = await request(verify_photo, SOURCE, url)
                    if fields['photo']['state'] == 'working':
                        break
                fields.pop('pending')
        except httpx.HTTPStatusError as failure:
            stop_code = failure.response.status_code
            restricted = stop_code in (401, 403, 407, 429) or 'retry-after' in failure.response.headers
            status = 'source_restricted' if restricted else 'source_error'
            break
        except (TimeoutError, httpx.RequestError):
            status = 'time_limit' if loop.time() >= deadline else 'source_error'
            break
        checkpoint(path, report, anchors)
    report['last_run'] = {'status': status, 'requests': requests, 'http_status': stop_code}
    checkpoint(path, report, anchors)


async def run(args):
    context, anchors = load_sample(args.runtime, args.store, args.query, getattr(args,'channel',CHANNEL))
    path = args.report
    destination = getattr(args,'publish_to',None)
    if path.is_relative_to(args.runtime):
        raise ValueError('Сохраняйте измерение за пределами исходного архива SQLite.')
    with path.with_suffix(path.suffix + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            report = json.loads(path.read_text(encoding='utf-8'))
            if (report.get('scope') != REPORT_SCOPE or report.get('context') != context
                    or report.get('anchors') != anchors):
                raise ValueError('Выходной отчёт относится к другому проходу «Дикси».')
            if not observations_match(anchors, report.get('observations')):
                raise ValueError('Наблюдения в отчёте расходятся с сохранёнными артикулами.')
            if destination:
                from grocery.dixy_field_store import DixyProductFields
                published = DixyProductFields(destination).publish(anchors,report['observations'])
                return {'published':published, 'context':context}
            if report.get('last_run', {}).get('status') == 'source_restricted':
                raise ValueError('Источник ограничил этот проход. Сохранённое измерение оставлено без изменений.')
        else:
            if destination:
                raise ValueError('Сначала нужен сохранённый отчёт проверки полей «Дикси».')
            report = {'scope': REPORT_SCOPE, 'context': context, 'anchors': anchors, 'observations': {},
                      'price_is_archived': True, 'branch_catalog_total_known': False, 'shelf_reference': 'missing'}
        transport = Transport(args.runtime)
        try:
            await inspect(transport.http, path, report, anchors, args.max_cards, args.seconds)
        finally:
            await transport.close()
    return {key: report[key] for key in ('context', 'catalog_fields', 'public_detail_status',
                                        'public_details_pending', 'last_run')}


def main():
    parser = argparse.ArgumentParser(description='КБЖУ и фото точных артикулов архивного прохода «Дикси».')
    parser.add_argument('--runtime', type=Path, required=True, help='Архив с catalog-progress.sqlite3, только чтение.')
    parser.add_argument('--store', required=True)
    parser.add_argument('--channel', choices=PRICE_CONTEXT, default=CHANNEL, help='Канал сохранённого адресного прохода.')
    parser.add_argument('--query', required=True)
    parser.add_argument('--report', type=Path, required=True, help='Отдельный JSON, используется для продолжения.')
    parser.add_argument('--max-cards', type=int, default=8, choices=range(1, 21), metavar='1..20')
    parser.add_argument('--seconds', type=int, default=45, choices=range(10, 91), metavar='10..90')
    parser.add_argument('--publish-to', type=Path, help='Перенести проверенные поля из готового отчёта. Без запросов в магазин.')
    args = parser.parse_args()
    args.runtime = args.runtime.expanduser().resolve()
    args.report = args.report.expanduser().resolve()
    if args.publish_to:
        args.publish_to = args.publish_to.expanduser().resolve()
    try:
        result = asyncio.run(run(args))
    except (OSError, sqlite3.Error, ValueError) as failure:
        parser.exit(1, f'{failure}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
