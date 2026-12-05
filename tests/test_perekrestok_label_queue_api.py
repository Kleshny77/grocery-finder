import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.shopping_api import QueueRequest, install


GENERATION = 'a' * 64
AUDIT = {'queue_id': 'selected-cursor', 'perekrestok_label_limit': 4,
         'perekrestok_label_generation': GENERATION}


@pytest.mark.parametrize('overrides', [
    {'queue_id': None},
    {'perekrestok_label_limit': None},
    {'perekrestok_label_limit': 0},
    {'perekrestok_label_limit': 5},
    {'perekrestok_label_limit': True},
    {'perekrestok_label_generation': None},
    {'perekrestok_label_generation': 'a' * 63},
    {'perekrestok_label_generation': 'A' * 64},
    {'perekrestok_label_generation': GENERATION + '\n'},
    {'magnolia_field_limit': 1},
    {'globus_field_limit': 1},
    {'x5_field_limit': 1, 'x5_field_generation': 'a' * 32},
    {'perekrestok_menu': {'store_id': '410'}},
    {'perekrestok_category': {'store_id': '410', 'category_id': 117}},
    {'globus_discovery': True},
    {'retry_prices': True},
    {'repair_price_evidence': True},
])
def test_perekrestok_label_request_rejects_malformed_or_mixed_modes(overrides):
    with pytest.raises(ValidationError):
        QueueRequest.model_validate(AUDIT | overrides)


@pytest.mark.asyncio
async def test_perekrestok_label_job_dispatch_and_idempotency(tmp_path, monkeypatch):
    engine, app = Engine(tmp_path), FastAPI()
    jobs = SearchJobs(engine.search)
    install(app, engine, jobs)
    called = []

    async def audit_labels(target, queue_id, limit, budget_seconds, **options):
        assert target is engine
        called.append((queue_id, limit, budget_seconds, options))
        return {'status': 'complete'}

    monkeypatch.setitem(sys.modules, 'grocery.perekrestok_field_audit', SimpleNamespace(audit_labels=audit_labels))
    payload = AUDIT | {'budget_seconds': 25, 'expected_last_attempt': 123.0, 'idle_only': True}
    headers = {'Idempotency-Key': 'perekrestok-label-test'}
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as api:
            capabilities = (await api.get('/api/shopping-capabilities')).raise_for_status().json()
            capability = capabilities['catalog_category_queue']['perekrestok']
            assert capability['field_audit_limit'] == 'perekrestok_label_limit'
            assert capability['field_generation'] == 'perekrestok_label_generation'
            response = await api.post(capability['endpoint'], json=payload, headers=headers)
            job = response.raise_for_status().json()
            job_id = job['job_id']
            while job['status'] in {'running', 'queued'}:
                job = (await api.get(f'/api/catalog-queue/jobs/{job_id}')).raise_for_status().json()
            assert job['status'] == 'complete'
            replay = await api.post(capability['endpoint'], json=payload, headers=headers)
            assert replay.raise_for_status().json()['job_id'] == job_id
            conflict = await api.post(capability['endpoint'], json=payload | {'perekrestok_label_limit': 1},
                                      headers=headers)
            assert conflict.status_code == 409
        assert called == [('selected-cursor', 4, 25, {
            'expected_last_attempt': 123.0, 'expected_generation': GENERATION, 'idle_only': True})]
        legacy_payload = QueueRequest(queue_id='selected-cursor').model_dump()
        assert 'perekrestok_label_limit' not in legacy_payload
        assert 'perekrestok_label_generation' not in legacy_payload
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()
