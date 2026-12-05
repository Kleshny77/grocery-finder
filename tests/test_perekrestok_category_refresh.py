from copy import deepcopy
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace

import pytest

from grocery import perekrestok_catalog as catalog
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import CatalogQueue
from grocery.engine import Engine
from grocery.perekrestok_progress import import_category_pass
from tests import test_perekrestok_category_progress as fixtures
from tests.test_magnolia_category import category_api, continue_category
from tests.test_perekrestok_category_cursor import only_category, raw_category
from tests.test_perekrestok_category_head import queue_request, start_section
from tests.test_perekrestok_category_progress import CATEGORY_ID, FIRST_PRODUCT, LAST_PRODUCT, STORE_ID, block_external_http


SCOPE = 'selected_store_category_feed'


@pytest.fixture
def clock(monkeypatch):
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(time, 'time', now.timestamp)
    return now


async def category_report(monkeypatch, observed_at):
    with monkeypatch.context() as reader:
        reader.setattr(fixtures, 'datetime', SimpleNamespace(now=observed_at.astimezone))
        return await fixtures.category_report(reader)


async def seed_completed(runtime, monkeypatch, observed_at):
    report = await category_report(monkeypatch, observed_at)
    import_category_pass(runtime, report, STORE_ID)
    row = only_category(CatalogQueue(runtime))
    assert row['status'] == 'complete' and row['state']['next_offset'] is None
    return row, raw_category(runtime)


def fresh_windows(report):
    first, last = report['pages']
    first['offers'][0]['price_rub'] = 54.99
    opening = report | {'pages': [first], 'unique_skus_returned': 48, 'end_of_feed_reported': False}
    tail = report | {'pages': [last], 'unique_skus_returned': 3, 'checked_boundary_page': 1,
                     'prior_sku_ids': sorted(first['sku_rows'])}
    return opening, tail


def mock_windows(monkeypatch, opening, tail):
    calls = []

    async def inspect_category(transport, store_id, *, category_id, previous=None, max_requests, **kwargs):
        assert store_id == STORE_ID and category_id == CATEGORY_ID
        calls.append(max_requests)
        if previous is None:
            assert max_requests == 6
            return deepcopy(opening)
        assert max_requests == 7
        assert previous['category_head']['generation'] == opening['category_head']['generation']
        return deepcopy(tail)

    monkeypatch.setattr(catalog, 'inspect_catalog', inspect_category)
    return calls


def refresh_request(row):
    return {'store_id': STORE_ID, 'category_id': CATEGORY_ID, 'refresh_completed': True,
            'expected_generation': row['state']['perekrestok_category']['generation'],
            'expected_last_attempt': row['last_attempt']}


async def explicit_refresh(api, key, plan):
    return await queue_request(api, key, {'perekrestok_category': plan, 'max_requests': 6})


async def public_pass(api):
    response = await api.get('/api/catalog-progress', params={'perekrestok_store_id': STORE_ID})
    row, = [row for row in response.raise_for_status().json()['passes'] if row['scope'] == SCOPE]
    return row


@pytest.mark.asyncio
async def test_same_day_refresh_publishes_only_after_terminal_and_archives_original_prices(tmp_path, monkeypatch, clock):
    completed, original = await seed_completed(tmp_path, monkeypatch, clock - timedelta(minutes=10))
    opening, tail = fresh_windows(await category_report(monkeypatch, clock))
    calls = mock_windows(monkeypatch, opening, tail)
    original_category = original['published_category']
    old_generation = original_category['generation']
    new_generation = opening['category_head']['generation']
    plan = refresh_request(completed)

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            repeat = await start_section(api, key='same-day-ordinary', store_id=STORE_ID)
            assert repeat['status'] == 'already_started' and calls == []

            old_attempt = plan | {'expected_last_attempt': plan['expected_last_attempt'] - 1}
            stale_attempt = await explicit_refresh(api, 'stale-category-attempt', old_attempt)
            assert stale_attempt['status'] == 'cursor_already_advanced' and calls == []

            refreshed = await explicit_refresh(api, 'same-day-refresh', plan)
            assert refreshed['status'] == 'refreshed' and refreshed['publication_pending'] is True
            assert refreshed['queue_id'] == completed['id'] and refreshed['next_position'] == 48
            assert raw_category(tmp_path) == original
            while_pending = await public_pass(api)
            assert while_pending['published_category']['generation'] == old_generation
            assert while_pending['refresh_pending']['generation'] == new_generation
            assert 'previous_pass' not in while_pending
            assert while_pending['freshness']['price']['fresh'] == 2
            assert while_pending['freshness']['stock'] == {'fresh': 0, 'stale': 2, 'expired': 0, 'unknown': 49}
            assert while_pending['freshness']['catalog_availability']['unknown'] == 51

            pending = only_category(engine.catalog_queue)
            tail_result = await continue_category(api, pending)
            assert tail_result['status'] == 'continued' and tail_result['next_position'] is None
            current = await public_pass(api)
            assert current['published_category']['generation'] == new_generation
            assert 'refresh_pending' not in current
            assert current['end_reached'] is True and current['unique_products_read'] == 51
            assert current['total'] is None and current['full_assortment_verified'] is False
            assert current['freshness']['stock']['fresh'] == 2
            history = current['previous_pass']
            assert (history['generation'], history['historical'], history['observed_at']) == (
                old_generation, True, original['last_observed_at'])
            assert (history['observed_skus'], history['address_prices']) == (51, 2)
            assert history['replaced_at'] > history['observed_at']

            replaced = raw_category(tmp_path)
            assert replaced['sku_prices'][FIRST_PRODUCT]['price_rub'] == 54.99
            assert replaced['sku_prices'][FIRST_PRODUCT]['observed_at'] == opening['pages'][0]['observed_at']
            assert replaced['sku_prices'][LAST_PRODUCT]['observed_at'] == tail['pages'][0]['observed_at']
            archived = CatalogProgress(tmp_path).archived_perekrestok_pass(
                STORE_ID, original_category['selected_sap_id'], CATEGORY_ID, old_generation)
            assert archived == original
            progress = CatalogProgress(tmp_path)
            writes = [batch for batch in engine.catalog_queue.batches()
                      if (batch['depth'] or {}).get('perekrestok_refresh_from') == old_generation]
            assert len(writes) == 2
            for batch in reversed(writes):
                progress.record(**batch['depth'],batch_id=batch['id'])
            assert raw_category(tmp_path) == replaced
            assert progress.archived_perekrestok_pass(
                STORE_ID, original_category['selected_sap_id'], CATEGORY_ID, old_generation) == original

            stale = await explicit_refresh(api, 'stale-category-refresh', plan)
            assert stale['status'] == 'cursor_already_advanced'
            assert raw_category(tmp_path) == replaced
            assert calls == [6, 7]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_denied_refresh_preserves_complete_current_pass_and_respects_pause(tmp_path, monkeypatch, clock):
    completed, original = await seed_completed(tmp_path, monkeypatch, clock - timedelta(minutes=10))
    calls = []

    async def denied(transport, store_id, *, category_id, previous=None, **kwargs):
        calls.append((store_id, category_id, previous))
        return {'source': 'perekrestok', 'status': 'network_blocked', 'error_code': 'http_forbidden',
                'failure_scope': 'source', 'http_status': 403}

    monkeypatch.setattr(catalog, 'inspect_catalog', denied)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            before = await public_pass(api)
            result = await explicit_refresh(api, 'denied-category-refresh', refresh_request(completed))
            assert result['status'] == 'http_forbidden' and result['retry_after'] > time.time()
            assert (await public_pass(api)) == before
            current = only_category(engine.catalog_queue)
            assert current['state'] == completed['state'] and current['status'] == 'complete'
            assert raw_category(tmp_path) == original

            again = await explicit_refresh(api, 'paused-category-refresh', refresh_request(current))
            assert again['status'] == 'backoff' and again['retry_after'] == result['retry_after']
            assert calls == [(STORE_ID, CATEGORY_ID, None)]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_ordinary_start_refreshes_previous_day_completed_pass(tmp_path, monkeypatch, clock):
    completed, original = await seed_completed(tmp_path, monkeypatch, clock - timedelta(days=1))
    opening, tail = fresh_windows(await category_report(monkeypatch, clock))
    calls = mock_windows(monkeypatch, opening, tail)

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            refreshed = await start_section(api, key='next-day-ordinary', store_id=STORE_ID)
            assert refreshed['status'] == 'refreshed' and refreshed['publication_pending'] is True
            assert refreshed['queue_id'] == completed['id'] and refreshed['next_position'] == 48
            assert raw_category(tmp_path) == original
            pending = only_category(engine.catalog_queue)['state']
            assert pending['perekrestok_category']['generation'] == opening['category_head']['generation']
            assert calls == [6]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_background_queue_refreshes_completed_category_after_age_limit(tmp_path, monkeypatch, clock):
    from grocery.background_maintenance import prepare_catalog_attempt
    from grocery.catalog_queue import perekrestok_refresh_due, scheduled_at

    completed, original = await seed_completed(tmp_path, monkeypatch, clock - timedelta(days=2))
    opening, tail = fresh_windows(await category_report(monkeypatch, clock))
    calls = mock_windows(monkeypatch, opening, tail)
    due = perekrestok_refresh_due(completed)
    assert due == completed['state']['read_at'] + 24 * 3600
    assert scheduled_at(completed, {'source_paused_until':{'perekrestok':due+3600}}) == due+3600
    attempt = prepare_catalog_attempt(tmp_path,{})
    assert attempt['request']['queue_id'] == completed['id']
    assert attempt['request']['max_requests'] == 6

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await queue_request(api,'scheduled-category-refresh',attempt['request'])
            assert result['status'] == 'refreshed' and result['publication_pending']
            assert raw_category(tmp_path) == original
            assert calls == [6]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_scheduled_refresh_upgrades_completed_pass_older_than_generation_tracking(tmp_path, monkeypatch, clock):
    from contextlib import closing
    import json
    import sqlite3

    from grocery.background_maintenance import prepare_catalog_attempt
    from grocery.catalog_queue import perekrestok_refresh_due
    from grocery.perekrestok_progress import completed_category

    completed, original = await seed_completed(tmp_path, monkeypatch, clock - timedelta(days=2))
    category = original['published_category']
    category.pop('generation')
    category.pop('head')
    fingerprint = category['report_fingerprint']
    completed['state']['perekrestok_category'] = category
    with closing(sqlite3.connect(tmp_path/'catalog-queue.sqlite3')) as db, db:
        db.execute('UPDATE cursors SET data=? WHERE id=?', (json.dumps(completed),completed['id']))
    with closing(sqlite3.connect(tmp_path/'catalog-progress.sqlite3')) as db, db:
        db.execute('UPDATE passes SET data=? WHERE key=?', (json.dumps(original),original['key']))

    assert completed_category(tmp_path, completed) == original
    assert perekrestok_refresh_due(completed) == completed['state']['read_at'] + 24 * 3600
    attempt = prepare_catalog_attempt(tmp_path,{})
    assert attempt['request']['queue_id'] == completed['id']
    assert attempt['request']['max_requests'] == 6

    opening, tail = fresh_windows(await category_report(monkeypatch, clock))
    calls = mock_windows(monkeypatch, opening, tail)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            result = await queue_request(api,'legacy-category-refresh',attempt['request'])
            assert result['status'] == 'refreshed' and result['publication_pending']
            assert result['queue_id'] == completed['id']
            assert raw_category(tmp_path) == original
            assert 'generation' not in (await public_pass(api))['published_category']

            pending = only_category(engine.catalog_queue)
            assert pending['state']['perekrestok_refresh_from'] == fingerprint
            tail_result = await continue_category(api,pending)
            assert tail_result['status'] == 'continued' and not tail_result['publication_pending']
            current = await public_pass(api)
            assert current['end_reached'] and current['unique_products_read'] == 51
            assert current['published_category']['generation'] == opening['category_head']['generation']
            assert current['previous_pass']['generation'] is None
            assert current['previous_pass']['report_fingerprint'] == fingerprint
            progress = CatalogProgress(tmp_path)
            assert progress.archived_perekrestok_pass(
                STORE_ID,category['selected_sap_id'],CATEGORY_ID,fingerprint) == original
            assert completed_category(tmp_path, only_category(engine.catalog_queue)) is not None
            assert calls == [6,7]
    finally:
        await engine.transport.close()
