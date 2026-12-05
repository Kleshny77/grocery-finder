import json
import time

import httpx
import pytest
from pydantic import ValidationError

from grocery import background_maintenance as maintenance
from grocery.shopping_api import QueueRequest
from tests.test_background_maintenance import cursor


@pytest.mark.parametrize('changed', [
    {'queue_id': None},
    {'expected_last_attempt': None},
    {'expected_last_attempt': float('nan')},
    {'amwine_photo_limit': 0},
    {'amwine_photo_limit': 5},
    {'amwine_photo_limit': True},
    {'retry_prices': True},
    {'repair_price_evidence': True},
    {'max_pages': 2},
    {'globus_discovery': True},
    {'magnolia_field_limit': 1},
    {'x5_field_limit': 1, 'x5_field_generation': 'a' * 32},
    {'perekrestok_menu': {'store_id': '998'}},
])
def test_amwine_photo_request_rejects_mixed_modes_and_requires_exact_attempt(changed):
    fields = {'queue_id': 'photos', 'amwine_photo_limit': 4, 'expected_last_attempt': 1_790_000_000.125}
    with pytest.raises(ValidationError):
        QueueRequest.model_validate(fields | changed)


def test_amwine_photo_requests_are_bounded_and_keep_older_queue_fingerprints():
    version = 1_790_000_000.125
    ordinary = QueueRequest.model_validate({'queue_id': 'photos', 'expected_last_attempt': version})
    assert 'amwine_photo_limit' not in ordinary.model_dump()
    assert ordinary.max_requests == 150
    photo = QueueRequest.model_validate(ordinary.model_dump() | {'amwine_photo_limit': 4})
    assert photo.max_requests == 4 and photo.expected_last_attempt == version
    photo_with_lower_budget = QueueRequest.model_validate(photo.model_dump() | {'max_requests': 2})
    assert photo_with_lower_budget.max_requests == 2


def test_amwine_field_slot_uses_only_photo_mode_and_backs_off_on_unavailable_store(tmp_path, monkeypatch):
    from grocery import amwine_photo_audit

    row = cursor('amwine', 'photo-work')
    row['state'].update(source='amwine', sales_channel='direct', scope='category_then_branch_cards',
                        query='категория снеки', am_category='/catalog/product/sneki/')
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: [row])
    def field_plan(progress, row, *, now, nutrition=False):
        count = 0 if nutrition else 7
        return {'pending': count, 'ready': count, 'retry_after': 0}

    monkeypatch.setattr(amwine_photo_audit, 'field_plan', field_plan)
    state = {'batches_started': maintenance.FIELD_AUDIT_SLOT - 1}
    deadline = time.time() + maintenance.JOB_FAILURE_COOLDOWN + 100
    summary = {'checked': 0, 'pending': 7}
    posts = []

    def handle(request):
        if request.url.path == '/api/shopping-capabilities':
            return httpx.Response(200, json={'catalog_category_queue': {
                'amwine': {'field_audit_limit': 'amwine_photo_limit'},
            }})
        if request.method == 'POST':
            assert request.url.path == '/api/catalog-queue/continue'
            posts.append(json.loads(request.content))
            return httpx.Response(200, json={'status': 'running', 'job_id': 'amwine-photos'})
        assert request.url.path == maintenance.JOBS + 'amwine-photos'
        return httpx.Response(200, json={
            'status': 'amwine_photo_store_unavailable', 'retry_after': deadline, 'field_audit': summary,
            'continuation': {'pages_read': 99}, 'search_id': 'no-price-read',
        })

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        maintenance.catalog_tick(tmp_path, client, state, None)

    request, = posts
    assert request == {'queue_id': row['id'], 'expected_last_attempt': row['last_attempt'],
                       'budget_seconds': 60, 'amwine_photo_limit': 4, 'max_requests': 4,
                       'idle_only': True, 'retry_prices': False}
    batch = state['last_batch']
    assert batch['journal_status'] == 'field_audit' and batch['field_audit'] == summary
    assert batch['pages_read'] == batch['price_rows'] == 0 and not batch['new_deal_event_ids']
    work = maintenance.field_work_key(row['id'], row['last_attempt'])
    assert state['field_attempts'][work]['retry_after'] == deadline
    assert maintenance.select_field_audit(maintenance.CatalogProgress(tmp_path), [row], state,
                                          now=time.time()) == (None, True)


def recovery_fields():
    return {'queue_id': 'photos', 'amwine_photo_limit': 4, 'amwine_photo_recover': True,
            'expected_last_attempt': 1_790_000_000.125}


@pytest.mark.parametrize('changed', [
    {'amwine_photo_limit': None},
    {'amwine_photo_recover': 1},
    {'expected_last_attempt': None},
    {'retry_prices': True},
    {'max_requests': 0},
])
def test_amwine_photo_recovery_requires_exact_photo_job(changed):
    with pytest.raises(ValidationError):
        QueueRequest.model_validate(recovery_fields() | changed)


def test_amwine_photo_recovery_adds_only_two_requests_and_keeps_old_job_fingerprint():
    fields = recovery_fields()
    photo = QueueRequest.model_validate(fields | {'amwine_photo_recover': False})
    assert photo.max_requests == 4 and 'amwine_photo_recover' not in photo.model_dump()
    recovery = QueueRequest.model_validate(fields | {'max_requests': 100})
    assert recovery.max_requests == 6 and recovery.model_dump()['amwine_photo_recover'] is True
    assert QueueRequest.model_validate(fields | {'max_requests': 3}).max_requests == 3


@pytest.mark.asyncio
async def test_amwine_photo_recovery_dispatches_to_normal_queue_job(tmp_path, monkeypatch):
    from grocery import amwine_photo_audit
    from grocery.engine import Engine
    from tests.test_magnolia_category import category_api
    from tests.test_perekrestok_category_head import queue_request

    engine = Engine(tmp_path)
    observed = []

    async def audit_photos(actual_engine, queue_id, limit, seconds, **options):
        assert actual_engine is engine
        observed.append((queue_id, limit, seconds, options))
        return {'status': 'fixture_done'}

    monkeypatch.setattr(amwine_photo_audit, 'audit_photos', audit_photos)
    try:
        async with category_api(engine) as client:
            capabilities = (await client.get('/api/shopping-capabilities')).json()
            assert capabilities['catalog_category_queue']['amwine']['field_audit_recover'] == 'amwine_photo_recover'
            fields = recovery_fields() | {'budget_seconds': 25}
            assert (await queue_request(client, 'photo-recovery-wiring', fields))['status'] == 'fixture_done'
            assert (await queue_request(client, 'photo-only-wiring', fields | {
                'amwine_photo_recover': False,
            }))['status'] == 'fixture_done'
        options = {'expected_last_attempt': fields['expected_last_attempt'], 'idle_only': False}
        assert observed == [('photos', 4, 25, options | {'recover': True}), ('photos', 4, 25, options)]
    finally:
        await engine.transport.close()


def as_amwine_row(key):
    row = cursor('amwine', key)
    row['state'].update(source='amwine', sales_channel='direct', scope='category_then_branch_cards',
                        query='категория снеки', am_category='/catalog/product/sneki/')
    return row


def test_amwine_photo_recovery_waits_for_stored_links_during_backoff(tmp_path, monkeypatch):
    from grocery import amwine_photo_audit

    row = as_amwine_row('photo-delay')
    attempts = []
    now = time.time()

    def field_plan(progress, candidate, *, now, recover=False, nutrition=False):
        attempts.append((recover,nutrition))
        return {'pending': 2 if not nutrition else 0, 'ready': 0, 'retry_after': now + 60}

    monkeypatch.setattr(amwine_photo_audit, 'field_plan', field_plan)
    assert maintenance.select_field_audit(maintenance.CatalogProgress(tmp_path), [row], {}, now=now) == (None, True)
    assert attempts == [(False,False),(False,True)]


@pytest.mark.parametrize('supported', [True, False])
def test_amwine_photo_recovery_scheduling_respects_capability_without_disabling_existing_work(
        tmp_path, monkeypatch, supported):
    from grocery import amwine_photo_audit

    recovery_row = as_amwine_row('recover-links')
    ordinary_row = as_amwine_row('verify-links')
    ordinary_row['state']['store'] = ordinary_row['state']['store'] | {'id': 'another-branch'}
    ordinary_row['last_attempt'] = recovery_row['last_attempt'] - 1
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: [recovery_row, ordinary_row])

    def field_plan(progress, row, *, now, recover=False, nutrition=False):
        if nutrition:
            count = 0
        elif row['id'] == 'recover-links':
            count = 2 if recover else 0
        else:
            assert not recover
            count = 1
        return {'pending': count, 'ready': count, 'retry_after': 0}

    monkeypatch.setattr(amwine_photo_audit, 'field_plan', field_plan)
    state = {'batches_started': maintenance.FIELD_AUDIT_SLOT - 1}
    requested = []
    summary = {'checked': 0, 'pending': 2}

    def handle(request):
        match (request.method, request.url.path):
            case ('GET', '/api/shopping-capabilities'):
                ordinary = {'field_audit_limit': 'amwine_photo_limit'}
                recovery = {'field_audit_recover': 'amwine_photo_recover'} if supported else {}
                return httpx.Response(200, json={'catalog_category_queue': {'amwine': ordinary | recovery}})
            case ('POST', '/api/catalog-queue/continue'):
                requested.append(json.loads(request.content))
                return httpx.Response(200, json={'status': 'running', 'job_id': 'photos'})
            case _:
                assert request.url.path == maintenance.JOBS + 'photos'
                return httpx.Response(200, json={'status': 'photos_audited', 'field_audit': summary})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        maintenance.catalog_tick(tmp_path, client, state, None)

    request, = requested
    assert request['queue_id'] == ('recover-links' if supported else 'verify-links')
    assert request['amwine_photo_limit'] == 4 and request['max_requests'] == (6 if supported else 4)
    assert request.get('amwine_photo_recover', False) is supported
    assert state['last_batch'].get('amwine_photo_recover', False) is supported
    assert state['last_batch']['journal_status'] == 'field_audit'
    assert state['last_batch']['pages_read'] == state['last_batch']['price_rows'] == 0
    assert state['last_batch']['new_deal_event_ids'] == []
    assert (maintenance.AMWINE_PHOTO_RECOVERY_UNSUPPORTED not in state) is supported
    assert 'amwine_photos_unsupported_until' not in state


def nutrition_fields():
    return {'queue_id': 'nutrition', 'amwine_nutrition_limit': 4, 'expected_last_attempt': 1_790_000_000.125}


@pytest.mark.parametrize('changed', [
    {'queue_id': None},
    {'amwine_nutrition_limit': 0},
    {'amwine_nutrition_limit': 5},
    {'amwine_nutrition_limit': True},
    {'amwine_photo_limit': 4},
    {'amwine_photo_recover': True},
    {'expected_last_attempt': None},
    {'expected_last_attempt': float('nan')},
    {'retry_prices': True},
    {'repair_price_evidence': True},
    {'max_pages': 2},
    {'max_requests': 0},
])
def test_amwine_nutrition_requires_its_own_exact_bounded_field_job(changed):
    with pytest.raises(ValidationError):
        QueueRequest.model_validate(nutrition_fields() | changed)


def test_amwine_nutrition_keeps_prior_fingerprints_and_six_request_cap():
    assert 'amwine_nutrition_limit' not in QueueRequest.model_validate(recovery_fields()).model_dump()
    nutrition = QueueRequest.model_validate(nutrition_fields() | {'max_requests': 100})
    assert nutrition.max_requests == 6 and nutrition.model_dump()['amwine_nutrition_limit'] == 4
    assert QueueRequest.model_validate(nutrition_fields() | {'max_requests': 3}).max_requests == 3


@pytest.mark.asyncio
async def test_amwine_nutrition_dispatches_to_normal_queue_job(tmp_path, monkeypatch):
    from grocery import amwine_photo_audit
    from grocery.engine import Engine
    from tests.test_magnolia_category import category_api
    from tests.test_perekrestok_category_head import queue_request

    engine = Engine(tmp_path)
    observed = []

    async def audit_nutrition(actual_engine, queue_id, limit, seconds, **options):
        assert actual_engine is engine
        observed.append((queue_id, limit, seconds, options))
        return {'status': 'fixture_done'}

    monkeypatch.setattr(amwine_photo_audit, 'audit_nutrition', audit_nutrition, raising=False)
    try:
        async with category_api(engine) as client:
            capabilities = (await client.get('/api/shopping-capabilities')).json()['catalog_category_queue']['amwine']
            assert capabilities['nutrition_audit_limit'] == 'amwine_nutrition_limit'
            assert capabilities['field_audit_limit'] == 'amwine_photo_limit'
            fields = nutrition_fields() | {'budget_seconds': 25}
            assert (await queue_request(client, 'nutrition-wiring', fields))['status'] == 'fixture_done'
        assert observed == [('nutrition', 4, 25, {
            'expected_last_attempt': fields['expected_last_attempt'], 'idle_only': False,
        })]
    finally:
        await engine.transport.close()


@pytest.mark.parametrize('mode', ['photo', 'photo_delay', 'photo_retry', 'recovery', 'recovery_delay', 'no_media'])
def test_amwine_nutrition_uses_idle_media_slot_without_inheriting_media_retry(tmp_path, monkeypatch, mode):
    from grocery import amwine_photo_audit

    row = as_amwine_row('fields')
    now = time.time()
    state = {}
    if mode == 'photo_retry':
        key = maintenance.field_work_key(row['id'], row['last_attempt'])
        state['field_attempts'] = {key: {'retry_after': now + 60}}

    def field_plan(progress, row, *, now, recover=False, nutrition=False):
        if nutrition:
            return {'pending': 1, 'ready': 1, 'retry_after': 0}
        eligible_modes = {'recovery','recovery_delay'} if recover else {'photo','photo_delay','photo_retry'}
        pending = int(mode in eligible_modes)
        retry_after = now + 60 if pending and mode.endswith('_delay') else 0
        return {'pending': pending, 'ready': 0 if retry_after else pending, 'retry_after': retry_after}

    monkeypatch.setattr(amwine_photo_audit, 'field_plan', field_plan)
    selected, pending = maintenance.select_field_audit(maintenance.CatalogProgress(tmp_path), [row], state, now=now)
    assert pending and selected['id'] == row['id']
    assert selected.get('amwine_photo_recover', False) is (mode == 'recovery')
    assert selected.get('amwine_nutrition', False) is (mode not in {'photo','recovery'})


@pytest.mark.parametrize('supported', [True, False])
def test_amwine_nutrition_scheduler_preserves_photos_on_older_api_without_price_events(
        tmp_path, monkeypatch, supported):
    from grocery import amwine_photo_audit

    nutrition_row = as_amwine_row('read-labels')
    photo_row = as_amwine_row('verify-links')
    photo_row['state']['store'] = photo_row['state']['store'] | {'id': 'another-branch'}
    photo_row['last_attempt'] = nutrition_row['last_attempt'] - 1
    monkeypatch.setattr(maintenance.CatalogQueue, 'rows', lambda self: [nutrition_row, photo_row])

    def field_plan(progress, row, *, now, recover=False, nutrition=False):
        if row['id'] == 'read-labels':
            count = int(nutrition)
        else:
            count = int(not nutrition and not recover)
        return {'pending': count, 'ready': count, 'retry_after': 0}

    monkeypatch.setattr(amwine_photo_audit, 'field_plan', field_plan)
    state = {'batches_started': maintenance.FIELD_AUDIT_SLOT - 1}
    requested = []
    summary = {'attempted': 1}

    def handle(request):
        match (request.method, request.url.path):
            case ('GET', '/api/shopping-capabilities'):
                ordinary = {'field_audit_limit': 'amwine_photo_limit'}
                nutrition = {'nutrition_audit_limit': 'amwine_nutrition_limit'} if supported else {}
                return httpx.Response(200, json={'catalog_category_queue': {'amwine': ordinary | nutrition}})
            case ('POST', '/api/catalog-queue/continue'):
                requested.append(json.loads(request.content))
                return httpx.Response(200, json={'status': 'running', 'job_id': 'fields'})
            case _:
                assert request.url.path == maintenance.JOBS + 'fields'
                return httpx.Response(200, json={'status': 'nutrition_audited' if supported else 'photos_audited',
                    'field_audit': summary, 'continuation': {'pages_read': 99}, 'search_id':'no-price-read'})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        maintenance.catalog_tick(tmp_path, client, state, None)

    request, = requested
    assert request['queue_id'] == ('read-labels' if supported else 'verify-links')
    assert request['max_requests'] == (6 if supported else 4)
    assert request['amwine_nutrition_limit' if supported else 'amwine_photo_limit'] == 4
    assert ('amwine_photo_limit' not in request) is supported
    batch = state['last_batch']
    assert batch['journal_status'] == 'field_audit' and batch['field_audit'] == summary
    assert batch['pages_read'] == batch['price_rows'] == 0 and batch['new_deal_event_ids'] == []
    assert batch['field_work_key'] == maintenance.field_work_key(request['queue_id'], request['expected_last_attempt'],
        maintenance.AMWINE_NUTRITION_ATTEMPT if supported else None)
    assert ('amwine_nutrition_unsupported_until' not in state) is supported
    assert 'amwine_photos_unsupported_until' not in state
