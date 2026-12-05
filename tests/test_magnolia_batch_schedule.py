import json
import time

import httpx
import pytest

from grocery import background_maintenance as maintenance
from grocery.magnolia_categories import CATEGORY_SCOPE


STORE = {'id': '185', 'name': 'Магнолия', 'address': 'Москва, Тестовая улица, 9',
         'latitude': 55.8, 'longitude': 37.7, 'distance_m': 200}
CAPABILITIES = '/api/shopping-capabilities'
CONTINUE = '/api/catalog-queue/continue'


def category_cursor(key, now, *, path=None, store=None, channel='direct', refresh=False, age=60, retry_after=0):
    scope_path = f'/catalog/{path or key}/'
    return {'id': key, 'source': 'magnolia', 'status': 'complete' if refresh else 'pending',
            'last_attempt': now - age, 'retry_after': retry_after,
            'state': {'source': 'magnolia', 'scope': CATEGORY_SCOPE, 'sales_channel': channel,
                      'store': STORE | (store or {}), 'next_page': None if refresh else 1,
                      'read_at': now - 90000 if refresh else now - age, 'total_index_hits': 12,
                      'magnolia_category': {'path': scope_path, 'title': 'Раздел',
                                            'path_titles': [{'path': scope_path, 'title': 'Раздел'}]}}}


def batch_capability(maximum=3):
    return {'catalog_category_queue': {'magnolia': {'category_batch': 'magnolia_batch',
                                                    'max_batch_categories': maximum}}}


@pytest.mark.parametrize('refresh', [False, True])
def test_magnolia_batches_only_ready_distinct_categories_from_same_exact_branch(tmp_path, monkeypatch, refresh):
    now = time.time()
    primary = category_cursor('primary', now, refresh=refresh, age=3600)
    second = category_cursor('second', now, refresh=refresh,
                             store={'address': 'г. Москва, ул. Тестовая, д. 9', 'latitude': 55.80025})
    third = category_cursor('third', now, refresh=refresh)
    rows = [primary, category_cursor('another_store', now, refresh=refresh, store={'id':'186'}),
            category_cursor('another_address', now, refresh=refresh, store={'address':'Тестовая, 90'}),
            category_cursor('far_coordinates', now, refresh=refresh, store={'latitude':56.0}),
            category_cursor('missing_coordinates', now, refresh=refresh, store={'latitude':None}),
            category_cursor('delivery', now, refresh=refresh, channel='delivery_catalog'),
            category_cursor('same_path', now, refresh=refresh, path='primary'),
            category_cursor('different_class', now, refresh=not refresh),
            category_cursor('cursor_paused', now, refresh=refresh),
            category_cursor('source_row_paused', now, refresh=refresh, retry_after=now + 180),
            second, category_cursor('far_from_second', now, refresh=refresh, store={'latitude':55.79975}),
            third, category_cursor('over_limit', now, refresh=refresh)]
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: rows)

    attempt = maintenance.prepare_catalog_attempt(tmp_path, {
        'batches_started': 0 if refresh else 2, 'cursor_paused_until': {'cursor_paused': now + 180},
    })

    assert attempt['queue_id'] == primary['id']
    assert attempt['request'] == {'magnolia_batch':[
        {'queue_id': row['id'], 'expected_last_attempt': row['last_attempt']} for row in (primary, second, third)
    ], 'idle_only': True, 'retry_prices': False, 'budget_seconds': 60, 'max_pages': 1, 'max_requests': 10}


@pytest.mark.parametrize('pause_key, key', [('source_paused_until','magnolia'), ('branch_paused_until','magnolia:185')])
def test_magnolia_batch_respects_source_and_branch_pause(tmp_path, monkeypatch, pause_key, key):
    now = time.time()
    rows = [category_cursor('first', now), category_cursor('second', now)]
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: rows)
    state = {pause_key: {key: now + 180}}
    assert maintenance.prepare_catalog_attempt(tmp_path, state) is None
    assert state['status'] == 'backoff'


@pytest.mark.parametrize('use_field_audit', [False, True])
def test_magnolia_single_or_field_audit_preserves_original_request(tmp_path, monkeypatch, use_field_audit):
    now = time.time()
    primary = category_cursor('primary', now, age=3600)
    rows = [primary, category_cursor('ordinary', now)] if use_field_audit else [primary]
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: rows)
    if use_field_audit:
        monkeypatch.setattr(maintenance, 'select_field_audit', lambda *args, **kwargs: (primary, True))
    state = {'batches_started': 1 if use_field_audit else 2}
    body = maintenance.prepare_catalog_attempt(tmp_path, state)['request']

    assert body['queue_id'] == 'primary' and body['expected_last_attempt'] == primary['last_attempt']
    assert 'magnolia_batch' not in body
    if use_field_audit:
        assert body['magnolia_field_limit'] == 4 and body['max_requests'] == maintenance.FIELD_AUDIT_REQUESTS
    else:
        assert (body['max_pages'], body['max_requests']) == (3, 100)


def test_magnolia_batch_falls_back_to_original_single_on_old_server(tmp_path, monkeypatch):
    now = time.time()
    primary = category_cursor('primary', now, age=3600)
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: [primary, category_cursor('second', now)])
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == CAPABILITIES:
            return httpx.Response(200, json={'catalog_category_queue': {'magnolia': {'request_field':'magnolia_categories'}}})
        if request.url.path == CONTINUE:
            assert json.loads(request.content) == {'queue_id':'primary', 'expected_last_attempt': primary['last_attempt'],
                'idle_only':True, 'retry_prices':False, 'budget_seconds':60, 'max_pages':3, 'max_requests':100}
            return httpx.Response(200, json={'status':'running', 'job_id':'solo'})
        assert request.url.path == maintenance.JOBS + 'solo'
        return httpx.Response(200, json={'status':'complete'})

    with httpx.Client(base_url='http://test', transport=httpx.MockTransport(handle)) as client:
        maintenance.catalog_tick(tmp_path, client, {'batches_started':2}, None)

    assert calls == [CAPABILITIES, CONTINUE, maintenance.JOBS + 'solo']
    last = maintenance.read_status(tmp_path)['last_batch']
    assert last['queue_id'] == 'primary' and 'magnolia_batch' not in last


def test_magnolia_batch_replays_pending_start_and_counts_outbox_pages(tmp_path, monkeypatch):
    now = time.time()
    rows = [category_cursor('primary', now, age=3600), category_cursor('second', now)]
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: rows)
    batches = [{'depth': {'pages_read': 1}, 'offers': [object()], 'events_done': True} for _ in rows]
    monkeypatch.setattr(maintenance.CatalogQueue, 'batches', lambda self, *, job_id: batches if job_id == 'batch' else [])
    calls, posts = [], []
    result = {'status':'magnolia_batch_complete', 'pages_read':0,
              'category_results':[{'queue_id':r['id'], 'status':'complete', 'pages_read':1} for r in rows]}

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == CAPABILITIES:
            return httpx.Response(200, json=batch_capability())
        if request.url.path == CONTINUE:
            posts.append((request.headers['Idempotency-Key'], json.loads(request.content)))
            if len(posts) == 1:
                raise httpx.ReadTimeout('Job started before the response was lost', request=request)
            return httpx.Response(200, json={'status':'running', 'job_id':'batch'})
        assert request.url.path == maintenance.JOBS + 'batch'
        return httpx.Response(200, json=result)

    with httpx.Client(base_url='http://test', transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ReadTimeout):
            maintenance.catalog_tick(tmp_path, client, {'batches_started':2}, None)
        saved = maintenance.read_status(tmp_path)
        assert saved['pending_start']['queue_id'] == 'primary'
        assert saved['pending_start']['request'] == posts[0][1]
        assert 'queue_id' not in posts[0][1] and 'expected_last_attempt' not in posts[0][1]
        maintenance.catalog_tick(tmp_path, client, saved, None)

    assert calls == [CAPABILITIES, CONTINUE, CONTINUE, maintenance.JOBS + 'batch'] and posts[0] == posts[1]
    last = maintenance.read_status(tmp_path)['last_batch']
    assert last['queue_id'] == 'primary' and last['magnolia_batch'] == posts[0][1]['magnolia_batch']
    assert last['category_results'] == result['category_results']
    assert last['pages_read'] == last['price_rows'] == 2 and last['journal_status'] == 'recorded'


def test_magnolia_batch_start_rejection_pauses_primary(tmp_path, monkeypatch):
    now = time.time()
    rows = [category_cursor('primary', now, age=3600), category_cursor('second', now)]
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: rows)

    def handle(request):
        if request.url.path == CAPABILITIES:
            return httpx.Response(200, json=batch_capability())
        assert request.url.path == CONTINUE and 'magnolia_batch' in json.loads(request.content)
        return httpx.Response(422)

    with httpx.Client(base_url='http://test', transport=httpx.MockTransport(handle)) as client:
        maintenance.catalog_tick(tmp_path, client, {'batches_started':2}, None)

    saved = maintenance.read_status(tmp_path)
    assert saved['status'] == 'start_rejected' and 'pending_start' not in saved
    assert saved['cursor_paused_until']['primary'] > now


def test_magnolia_batch_typed_stop_pauses_failed_category_and_branch(tmp_path):
    pause = time.time()+7200
    active = {'job_id': 'job', 'queue_id': 'primary', 'source': 'magnolia', 'store_id': '185',
              'magnolia_batch': [{'queue_id':'primary'}, {'queue_id':'second'}]}
    result = {'status':'rate_limited', 'failure_scope':'branch', 'retry_after':pause,
              'stop_queue_id':'second', 'pages_read':1,
              'category_results':[{'queue_id':'primary', 'status':'complete', 'pages_read':1}]}

    def handle(request):
        assert request.url.path == maintenance.JOBS + 'job'
        return httpx.Response(200, json=result)

    with httpx.Client(base_url='http://test', transport=httpx.MockTransport(handle)) as client:
        maintenance.catalog_tick(tmp_path, client, {'active_job':active}, None)

    saved = maintenance.read_status(tmp_path)
    assert saved['branch_paused_until'] == {'magnolia:185':pause}
    assert saved['cursor_paused_until'] == {'second':pause}
    assert saved['last_batch']['pages_read'] == 1 and saved['last_batch']['reason'] == 'rate_limited'
