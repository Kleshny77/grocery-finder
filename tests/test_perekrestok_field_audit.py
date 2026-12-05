from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import json
import sqlite3
import time

import pytest

from grocery import perekrestok_catalog as catalog
from grocery import perekrestok_field_audit as audit
from grocery.background_maintenance import select_field_audit
from grocery.budget import consume, current_budget
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.models import SourceResult
from grocery.perekrestok_labels import PerekrestokLabels, exact_identity, verified_label
from grocery.perekrestok_progress import SCOPE, import_category_pass, refresh_anchor
from grocery.progress import current_job_id
from grocery.transport import NetworkBlocked
from tests.test_magnolia_category import category_api
from tests.test_perekrestok_category_head import queue_request
from tests.test_perekrestok_category_progress import block_external_http
from tests.test_perekrestok_labels import detail
from tests.test_perekrestok_native import CatalogTreeReader, DETAIL_FIXTURE


STORE_ID, SAP, CATEGORY = '410', '2017', 117
SKU = ['400000' + str(number) for number in range(1, 7)]
TITLE = 'Творог Тестовый 5% 180 г'
NUTRITION = {'basis': '100g', 'kcal': 111, 'protein': 16, 'fat': 5, 'carbs': 2}


class Worker(CatalogTreeReader):
    def __init__(self, *, failure=None):
        super().__init__()
        self.details = []
        self.failure = failure

    async def rpc(self, route, method='GET', body=None):
        if route == 'catalog/product/feed':
            return {'sapId': SAP, 'categoryId': CATEGORY,
                    'paginator': {'current': 1, 'step': 48, 'nextPageExists': False},
                    'items': [{'title': TITLE, 'masterData': {'plu': sku, 'slug': 'tvorog-'+sku,
                              'unitName': 'шт', 'quantum': 1000}, 'priceTag': {'price': 4999},
                               'balanceState': 'few'} for sku in SKU]}
        if route.startswith('catalog/product/plu'):
            consume()
            sku = route.removeprefix('catalog/product/plu')
            self.details.append(sku)
            if sku == SKU[2]:
                self.access_http_status = 404
                raise NetworkBlocked('HTTP 404')
            fixture = deepcopy(DETAIL_FIXTURE)
            fixture.update(plu=sku, title=TITLE)
            fixture['masterData']['plu'] = sku
            fixture['features'] = [{'title': 'Пищевая ценность на 100 г', 'items': [
                {'title': 'Ккал', 'displayValues': ['111 ккал']},
                {'title': 'Белки', 'displayValues': ['16 г']},
                {'title': 'Жиры', 'displayValues': ['5 г']},
                {'title': 'Углеводы', 'displayValues': ['2 г']}]}]
            if sku == SKU[3]:
                fixture['features'][0]['items'] = fixture['features'][0]['items'][1:2]
            return fixture
        if route == 'user/current' and self.details and self.failure:
            consume()
            raise NetworkBlocked('HTTP 403')
        return await super().rpc(route, method, body)

    async def _run_worker(self, operation, *, ready_timeout):
        try:
            return await operation()
        except NetworkBlocked:
            return SourceResult(source='perekrestok', status='network_blocked', error_code='http_forbidden',
                                browser_evidence={'failure_scope': 'branch', 'http_status': 403})


async def seed(engine):
    report = await catalog.read_category_products(Worker(), STORE_ID, CATEGORY, max_pages=1)
    assert report['end_of_feed_reported']
    import_category_pass(engine.transport.runtime, report, STORE_ID)
    row, = engine.catalog_queue.rows()
    return row


def stored_pass(runtime):
    return CatalogProgress(runtime).saved_pass('perekrestok', STORE_ID, 'direct', '', (SCOPE, SAP, CATEGORY))


def payload(row):
    return {'queue_id': row['id'], 'expected_last_attempt': row['last_attempt'], 'perekrestok_label_limit': 4,
            'perekrestok_label_generation': refresh_anchor(row['state']['perekrestok_category']), 'max_requests': 8}


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True])
async def test_queue_reuses_exact_labels_and_resumes_after_partial_label_outcomes(tmp_path, monkeypatch, legacy):
    worker = Worker()
    monkeypatch.setattr(audit, 'Perekrestok', lambda transport: worker)
    engine = Engine(tmp_path)
    try:
        row = await seed(engine)
        original = stored_pass(tmp_path)
        if legacy:
            category = original['published_category']
            category.pop('generation')
            category.pop('head')
            row['state']['perekrestok_category'] = category
            with closing(sqlite3.connect(tmp_path/'catalog-queue.sqlite3')) as db, db:
                db.execute('UPDATE cursors SET data=? WHERE id=?', (json.dumps(row), row['id']))
            with closing(sqlite3.connect(tmp_path/'catalog-progress.sqlite3')) as db, db:
                db.execute('UPDATE passes SET data=? WHERE key=?', (json.dumps(original), original['key']))
            assert payload(row)['perekrestok_label_generation'] == category['report_fingerprint']
        existing = detail() | {'sku': SKU[0], 'requested_sku': SKU[0], 'title': TITLE,
                              'source_url': catalog.API + 'catalog/product/plu' + SKU[0]}
        partial = existing | {'selected_store': row['state']['store'], 'detail_branch_verified': True,
                              'scope': 'selected_store_product_detail',
                              'nutrition': {'basis': '100g', 'protein': 16, 'carbs': 2}}
        assert PerekrestokLabels(tmp_path).publish([existing | {'nutrition': NUTRITION}, partial]) == 2
        assert audit.field_plan(tmp_path, row, now=time.time())['pending'] == 5
        selected, pending = select_field_audit(CatalogProgress(tmp_path), [row], {}, now=time.time())
        assert pending and selected['id'] == row['id']
        async with category_api(engine) as api:
            wrong = await queue_request(api, 'perekrestok-field-wrong-version',
                                        payload(row) | {'perekrestok_label_generation': 'a' * 64})
            assert wrong['status'] == 'catalog_generation_changed' and worker.details == []
            result = await queue_request(api, 'perekrestok-field-first', payload(row))
            assert result['status'] == 'labels_audited'
            assert result['request_budget']['used'] == result['request_budget']['limit'] == 8
            assert result['field_audit']['outcomes'] == dict(zip(SKU[1:5],
                ['complete', 'label_detail_not_found', 'incomplete_label', 'complete'], strict=True))
            assert result['field_audit']['labels_written'] == 3
            assert result['field_coverage']['nutrition']['confirmed'] == 3
            identity = exact_identity(SKU[3], TITLE)
            read_at = datetime.now(timezone.utc)
            saved = PerekrestokLabels(tmp_path).lookup([identity],read_at)
            observed, proof = verified_label(saved,identity,None,read_at)
            assert observed.protein == 16 and observed.kcal is None
            assert proof['observed_at']
            assert verified_label(saved,identity,None,read_at,require_complete=True) is None
            assert worker.details == SKU[1:5]
    finally:
        await engine.transport.close()

    engine = Engine(tmp_path)
    try:
        job = current_job_id.set(result['job_id'])
        try:
            replay = await audit.audit_labels(engine, row['id'], 4, 45,
                  expected_generation=payload(row)['perekrestok_label_generation'])
            assert replay['field_audit'] == result['field_audit'] and worker.details == SKU[1:5]
        finally:
            current_job_id.reset(job)
        async with category_api(engine) as api:
            resumed = await queue_request(api, 'perekrestok-field-resumed', payload(row))
            confirmed = (await api.get('/api/catalog-progress?perekrestok_store_id=410')).raise_for_status().json()
            category, = confirmed['passes']
            assert resumed['request_budget']['used'] == 5
            assert resumed['field_coverage']['nutrition'] == category['catalog_field_coverage']['nutrition']
            assert resumed['field_coverage']['nutrition']['confirmed'] == 4
            assert worker.details == SKU[1:]
            assert audit.field_plan(tmp_path, row, now=time.time())['retry_after'] > time.time()
            assert stored_pass(tmp_path) == original
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_forbidden_final_check_discards_the_group_and_pauses_the_branch(tmp_path, monkeypatch):
    worker = Worker(failure='403')
    monkeypatch.setattr(audit, 'Perekrestok', lambda transport: worker)
    engine = Engine(tmp_path)
    try:
        row = await seed(engine)
        original = stored_pass(tmp_path)
        async with category_api(engine) as api:
            failed = await queue_request(api, 'perekrestok-field-forbidden', payload(row))
            assert failed['status'] == 'http_forbidden' and failed['failure_scope'] == 'branch'
            assert failed['retry_after'] > time.time()
            blocked = await queue_request(api, 'perekrestok-field-paused', payload(row))
            assert blocked['status'] == 'backoff' and blocked['retry_after'] == failed['retry_after']
        assert worker.details == SKU[:4]
        assert stored_pass(tmp_path) == original
        assert not PerekrestokLabels(tmp_path).path.exists()
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_label_startup_failure_keeps_safe_diagnostics_and_pauses_source(tmp_path, monkeypatch):
    worker = Worker()

    async def blocked(operation, *, ready_timeout):
        return SourceResult(source='perekrestok', status='network_blocked', error_code='catalog_layout_unverified',
                            browser_evidence={'failure_scope': 'source', 'startup': {
                                'error': 'bootstrap_incomplete', 'navigation_status': 200, 'bootstrap_status': [],
                                'trace': {'api_requests': 0, 'script_responses': 4,
                                          'url': 'https://private-fixture-sentinel'}}})

    monkeypatch.setattr(worker, '_run_worker', blocked)
    monkeypatch.setattr(audit, 'Perekrestok', lambda transport: worker)
    engine = Engine(tmp_path)
    try:
        row = await seed(engine)
        async with category_api(engine) as api:
            failed = await queue_request(api, 'perekrestok-field-startup-closed', payload(row))
            assert failed['status'] == 'catalog_layout_unverified' and failed['failure_scope'] == 'source'
            assert failed['startup'] == {'error': 'bootstrap_incomplete', 'navigation_status': 200,
                                         'bootstrap_status': [], 'trace': {'api_requests': 0, 'script_responses': 4}}
            assert failed['request_budget']['used'] == 0
            delayed = await queue_request(api, 'perekrestok-field-startup-retry', payload(row))
            assert delayed['status'] == 'backoff' and delayed['retry_after'] == failed['retry_after']
        assert not PerekrestokLabels(tmp_path).path.exists()
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_category_generation_cannot_advance_during_label_commit(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    try:
        row = await seed(engine)
        real_read_group = audit.read_group
        monkeypatch.setattr(audit, 'Perekrestok', lambda transport: Worker())

        async def change_generation(*args):
            attempts = await real_read_group(*args)
            parent = current_budget.set(None)
            try:
                replacement = await seed(engine)
                assert replacement['state']['perekrestok_category']['generation'] != payload(row)['perekrestok_label_generation']
            finally:
                current_budget.reset(parent)
            return attempts

        monkeypatch.setattr(audit, 'read_group', change_generation)
        async with category_api(engine) as api:
            result = await queue_request(api, 'perekrestok-field-generation-change', payload(row))
            assert result['status'] == 'catalog_generation_changed'
        assert not PerekrestokLabels(tmp_path).path.exists()
    finally:
        await engine.transport.close()
