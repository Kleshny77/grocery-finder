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
    monkeypatch.setattr(amwine_photo_audit, 'field_plan', lambda *args, **kwargs: {
        'pending': 7, 'ready': 7, 'retry_after': 0,
    })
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
