"""Preserve an addressed, unsuccessful read of an official Dixy section."""

from contextlib import closing
from datetime import datetime, timezone
import re
import sqlite3

from .catalog_progress import CatalogProgress
from .coverage_signals import observe, report, stamp
from .ranking import normalized_address


CHANNEL = 'dixy_http_store'
SCOPE = 'selected_store_category_feed'
LISTING_PATH = '/ajax/listing-json.php'
LISTING_NOT_PUBLISHED = 'category_listing_context_not_published'
ERRORS = {401: 'needs_login', 403: 'http_forbidden', 429: 'rate_limited'}


def record_category_attempt(runtime, evidence):
    """Import a trusted local diagnostic, keeping the retailer's original times."""
    store_id = evidence.get('store_id')
    address = evidence.get('official_branch_address')
    url = evidence.get('category_url')
    started = stamp(evidence.get('started_at'))
    ended = stamp(evidence.get('ended_at'))
    if (evidence.get('source') != 'dixy' or not isinstance(store_id, str)
            or not re.fullmatch(r'[1-9][0-9]{0,11}', store_id)
            or not isinstance(address, str) or not normalized_address(address)
            or not isinstance(url, str)
            or not re.fullmatch(r'https://dixy\.ru/catalog/(?:[a-z0-9-]+/){1,8}', url)
            or not started or not ended or not started <= ended <= datetime.now(timezone.utc)):
        raise ValueError('dixy_category_context_unverified')

    control = evidence.get('control') or {}
    requests = evidence.get('requests') or []
    if (evidence.get('full_assortment_verified') is not False
            or not isinstance(control, dict)
            or any(type(control.get(field)) is not int or control[field] != 1
                   for field in ('returned_exact_articles', 'matching_address'))
            or not isinstance(requests, list) or not all(isinstance(item, dict) for item in requests)):
        raise ValueError('dixy_category_context_unverified')

    category_path = url.removeprefix('https://dixy.ru')
    url_and_code = [(item.get('path'), item.get('http_status')) for item in requests]
    control_and_page = [('/ajax/ajax.php', 200), ('/ajax/json.php', 200), (category_path, 200)]
    details = {'category_url': url, 'store_address': address, 'category_page_http_status': 200,
               'published_total_verified': False}
    if evidence.get('status') == LISTING_NOT_PUBLISHED:
        fields = ('category_links', 'category_initializer_mentions', 'category_initializers')
        if (url_and_code[-3:] != control_and_page
                or any(type(evidence.get(field)) is not int or evidence[field] != 0 for field in fields)):
            raise ValueError('dixy_category_access_unverified')
        reason = LISTING_NOT_PUBLISHED
    else:
        last_code = url_and_code[-1][1] if url_and_code else None
        if (evidence.get('status') != 'stopped' or type(evidence.get('category_initializers')) is not int
                or evidence['category_initializers'] != 1
                or type(last_code) is not int or last_code not in ERRORS
                or url_and_code[-4:] != control_and_page + [(LISTING_PATH, last_code)]):
            raise ValueError('dixy_category_access_unverified')
        reason = ERRORS[last_code]
        details['list_http_status'] = last_code

    progress = CatalogProgress(runtime)
    series = normalized_address(address) + ':' + category_path
    with closing(sqlite3.connect(progress.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        observe(db, source='dixy',store_id=store_id,channel=CHANNEL,scope=SCOPE,series=series,
                observed_at=ended.isoformat(),error=reason,failure_details=details)


def category_access_signals(path, store_id):
    return [signal for signal in report(path,{})['signals']
            if signal['source']=='dixy' and signal['store_id']==store_id and signal['channel']==CHANNEL
            and signal['scope']==SCOPE and signal['kind']=='reading_failed'
            and 'category_url' in signal['details']]


record_category_denial = record_category_attempt
category_denials = category_access_signals


def main():
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description='Сохранение датированного результата чтения раздела Дикси.')
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    try:
        record_category_attempt(args.runtime, json.loads(args.report.read_text(encoding='utf-8')))
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
