import asyncio
import json
import time

import httpx
import pytest

from grocery.background_maintenance import JOBS, catalog_tick, read_status
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import CatalogQueue
from grocery.magnolia_fields import field_anchors, field_summary
from grocery.models import Nutrition, now
from grocery.price_history import PriceHistory
from tests.test_magnolia import LAST_PAGE
from tests.test_magnolia_category import CATEGORY, category_page, category_request, stored_prices
from tests.test_magnolia_fields import FieldSource, PHOTO_PATH, install_source, new_engine


class CategoryWithoutReportedTotal(FieldSource):
    def handle(self, request):
        if request.url.path != CATEGORY:
            return super().handle(request)
        self.calls.append((request.method, request.url.path))
        listing = category_page((101, 102), price=91, navigation=LAST_PAGE)
        listing = listing.replace('data-m-product="102" data-price="91"', 'data-m-product="102" data-price="0"')
        return httpx.Response(200, text=listing)


@pytest.fixture
def ended_category(tmp_path, monkeypatch):
    source = CategoryWithoutReportedTotal()
    install_source(monkeypatch, source)

    async def seed():
        engine = await new_engine(tmp_path, source)
        try:
            await engine.search(category_request(CATEGORY))
            cursor, = engine.catalog_queue.rows()
            return cursor, stored_prices(engine)
        finally:
            await engine.transport.close()

    cursor, prices = asyncio.run(seed())
    progress, = CatalogProgress(tmp_path).rows()
    assert cursor['status'] == 'complete' and progress['end_reached']
    assert progress['total'] is None and not progress['complete']
    assert progress['field_audit']['pending'] == 2 and len(prices) == 1
    return cursor, prices


def saved_category(runtime, row):
    state = row['state']
    return CatalogProgress(runtime).saved_magnolia_category(state['store']['id'], state['query'], CATEGORY)


@pytest.mark.asyncio
async def test_idle_audit_yields_to_search_and_refuses_a_replaced_cursor(tmp_path, monkeypatch):
    from grocery.magnolia_fields import audit_fields

    source = CategoryWithoutReportedTotal()
    install_source(monkeypatch, source)
    engine = await new_engine(tmp_path, source)
    try:
        await engine.search(category_request(CATEGORY))
        cursor, = engine.catalog_queue.rows()
        calls = list(source.calls)

        async with engine.search_lock:
            busy = await audit_fields(engine, cursor['id'], 4, idle_only=True)
        assert busy == {'status': 'busy'}

        request = category_request(CATEGORY)
        engine.catalog_queue.restart_paged_index(request, cursor['state'])
        replaced = await audit_fields(engine, cursor['id'], 4, expected_last_attempt=cursor['last_attempt'])
        assert replaced == {'status': 'cursor_already_advanced'}
        assert source.calls == calls
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('unavailable_path','stop_reason','first_labels'), [
    ('/catalog/moloko_101/', 'category_detail_unavailable', 0),
    (PHOTO_PATH, 'photo_read_unverified', 1),
])
async def test_temporary_card_failure_does_not_block_other_variants(
        tmp_path, monkeypatch, unavailable_path, stop_reason, first_labels):
    from grocery.magnolia_fields import audit_fields

    class TemporaryFailure(CategoryWithoutReportedTotal):
        def handle(self, request):
            if request.url.path == unavailable_path:
                self.calls.append((request.method, request.url.path))
                return httpx.Response(503)
            return super().handle(request)

    source = TemporaryFailure()
    install_source(monkeypatch, source)
    engine = await new_engine(tmp_path, source)
    try:
        await engine.search(category_request(CATEGORY))
        cursor, = engine.catalog_queue.rows()

        first = await audit_fields(engine, cursor['id'], 1)
        assert first['status'] == 'field_audit_pending' and first['stop_reason'] == stop_reason
        assert first['field_coverage']['nutrition']['confirmed'] == first_labels
        assert first['field_audit']['pending'] == 2

        resumed = await audit_fields(engine, cursor['id'], 1)
        assert resumed['field_audit']['pending'] == 1
        assert source.details == ['/catalog/moloko_101/', '/catalog/moloko_102/']
        assert source.calls.count(('GET', unavailable_path)) == 1
    finally:
        await engine.transport.close()


def complete_field_audit(runtime, row):
    progress = CatalogProgress(runtime)
    category = saved_category(runtime, row)
    for sku, anchor in field_anchors(category).items():
        fields = {'detail_status': 'verified', 'variant_anchor': anchor, 'exact_name': anchor['name'],
                  'observed_at': now(), 'published_availability': 'unknown',
                  'nutrition': Nutrition().model_dump(), 'photo': {'state': 'not_published'}}
        assert progress.record_magnolia_fields(category, sku, anchor, fields)
    return {'status': 'field_audit_complete', **field_summary(saved_category(runtime, row))}


class NoDealLedger:
    def compare(self, *args, **kwargs):
        pytest.fail('A field audit must not run the deal comparison')


def test_background_magnolia_resumes_field_job_after_lost_post_response(tmp_path, ended_category):
    cursor, prices = ended_category
    original_pass = saved_category(tmp_path, cursor)
    original_pass.pop('sku_fields')
    attempts = []
    reads = []
    result = None

    def handle(request):
        nonlocal result
        if request.method == 'POST':
            assert request.url.path == '/api/catalog-queue/continue'
            body = json.loads(request.content)
            attempts.append((request.headers['Idempotency-Key'], body))
            if len(attempts) == 1:
                result = complete_field_audit(tmp_path, cursor)
                raise httpx.ReadTimeout('Job started before the response was lost', request=request)
            assert attempts[0] == attempts[1]
            return httpx.Response(200, json={'job_id': 'magnolia-fields', 'status': 'running'})
        assert request.method == 'GET' and request.url.path == JOBS + 'magnolia-fields'
        reads.append(request.url.path)
        return httpx.Response(200, json=result)

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ReadTimeout):
            catalog_tick(tmp_path, client, {}, NoDealLedger())
        saved = read_status(tmp_path)
        pending = saved['pending_start']
        attempt_key, body = attempts[0]
        assert pending['attempt_key'] == attempt_key and pending['request'] == body
        assert body['queue_id'] == cursor['id'] and body['expected_last_attempt'] == cursor['last_attempt']
        assert body['magnolia_field_limit'] == 4 and body['max_requests'] == 14 and body['budget_seconds'] == 60
        assert body['idle_only'] is True and body['retry_prices'] is False

        catalog_tick(tmp_path, client, saved, NoDealLedger())
        finished = read_status(tmp_path)
        assert 'active_job' not in finished and 'pending_start' not in finished
        batch = finished['last_batch']
        assert batch['journal_status'] == 'field_audit' and batch['reason'] == 'field_audit_complete'
        assert batch['field_audit'] == result['field_audit'] and batch['field_coverage'] == result['field_coverage']
        assert batch['field_audit']['pending'] == 0 and batch['field_audit']['details_verified'] == 2
        assert batch['pages_read'] == batch['price_rows'] == 0 and batch['new_deal_event_ids'] == []
        assert len(attempts) == 2 and len(reads) == 1

        catalog_tick(tmp_path, client, finished, NoDealLedger())
        assert len(attempts) == 2 and len(reads) == 1

    assert CatalogQueue(tmp_path).get(cursor['id']) == cursor
    after_pass = saved_category(tmp_path, cursor)
    after_pass.pop('sku_fields')
    assert after_pass == original_pass
    with PriceHistory(tmp_path).connect() as db:
        assert db.execute('SELECT identity, observed, price FROM prices ORDER BY identity, observed').fetchall() == prices


def test_background_magnolia_skips_pending_fields_during_publisher_cooldown(tmp_path, ended_category):
    cursor, _ = ended_category
    deadline = time.time() + 3600
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.method == 'POST':
            assert request.url.path == '/api/catalog-queue/continue'
            assert json.loads(request.content)['magnolia_field_limit'] == 4
            return httpx.Response(200, json={'job_id': 'magnolia-pause', 'status': 'running'})
        assert request.method == 'GET' and request.url.path == JOBS + 'magnolia-pause'
        return httpx.Response(200, json={'status': 'rate_limited', 'retry_after': deadline,
                                         **field_summary(saved_category(tmp_path, cursor))})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        catalog_tick(tmp_path, client, {}, NoDealLedger())
        saved = read_status(tmp_path)
        assert saved['last_batch']['reason'] == 'rate_limited'
        assert saved['last_batch']['field_audit']['pending'] == 2
        assert saved['source_paused_until']['magnolia'] >= deadline
        assert calls == ['/api/catalog-queue/continue', JOBS + 'magnolia-pause']

        catalog_tick(tmp_path, client, saved, NoDealLedger())
        assert calls == ['/api/catalog-queue/continue', JOBS + 'magnolia-pause']
