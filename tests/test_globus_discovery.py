import json
from copy import deepcopy
import sqlite3
from types import SimpleNamespace
import time

import httpx
import pytest

from grocery import globus_discovery as discovery
from grocery.budget import Budget, BudgetExceeded, consume, current_budget
from grocery.catalog_queue import CatalogQueue
from grocery.globus_catalog import inspect_navigation
from grocery.models import SearchRequest
from grocery.priority_lock import PriorityLock
from grocery.providers import Globus, store_model


PATH = '/catalog/fixture-117/'
PROMO = '/catalog/akcii-20/skidki-21/'
ZONES = {
    'home': {'address': 'Контрольная точка А', 'latitude': 55.8, 'longitude': 37.7, 'radius_m': 500},
    'pokra': {'address': 'Контрольная точка Б', 'latitude': 55.75, 'longitude': 37.6, 'radius_m': 500},
}


def native_store(store_id, latitude, longitude):
    return {'id': store_id, 'name': f'Глобус контрольный {store_id}',
            'full_addr': f'Москва, Контрольная улица, {store_id}',
            'location': {'latitude': latitude, 'longitude': longitude}}


class DiscoveryTransport:
    def __init__(self, runtime):
        self.runtime = runtime
        self.directory = {'data': {'stores': [
            native_store(901, 55.8, 37.7), native_store(902, 55.75, 37.6), native_store(903, 55.9, 37.9),
        ]}}
        self.calls = []
        self.selected = None
        self.menu_read = False
        self.fail_route = None
        self.fail_status = 429
        self.retry_after = '1200'
        self.wrong_after = False
        self.fail_budget = False
        self.menu = {'data': {'menu': {'catalog': [
            {'id': 117, 'name': 'Обычная категория', 'url': PATH},
            {'id': 20, 'name': 'Акции', 'url': '/catalog/akcii-20/', 'categories': [
                {'id': 21, 'name': 'Скидки', 'url': PROMO},
            ]},
        ]}}}

    async def json(self, url, *, method='GET', headers=None, json=None, **kwargs):
        consume()
        assert url.startswith(Globus.base)
        assert headers.get('X-App-Id') and 'Authorization' not in headers
        route = url.removeprefix(Globus.base)
        self.calls.append((route, method, deepcopy(json)))
        if route == self.fail_route:
            if self.fail_budget:
                raise BudgetExceeded
            response = httpx.Response(self.fail_status, headers={'Retry-After': self.retry_after},
                                      request=httpx.Request(method, url))
            raise httpx.HTTPStatusError('private response must not be surfaced', request=response.request, response=response)
        if route == 'directories/stores':
            assert method == 'GET' and kwargs['follow_redirects'] is False
            return deepcopy(self.directory)
        if route == 'context':
            if method == 'PATCH':
                assert kwargs['follow_redirects'] is False
                assert set(json) == {'context'} and json['context']['purchase_method'] == 1
                self.selected = json['context']['store_id']
                self.menu_read = False
                return {'data': {}}
            assert method == 'GET'
            return {'data': {'context': {'user_uuid': None, 'purchase_method': 1,
                'store_id': 9999 if self.wrong_after and self.menu_read else self.selected}}}
        assert route == 'header' and method == 'POST' and self.selected
        assert json == {'include': ['dropdown', 'menu']} and kwargs['follow_redirects'] is False
        self.menu_read = True
        return deepcopy(self.menu)


def make_engine(tmp_path, *, configured=True):
    if configured:
        (tmp_path / 'location.json').write_text(json.dumps(ZONES))
    transport = DiscoveryTransport(tmp_path)
    return SimpleNamespace(transport=transport, search_lock=PriorityLock(), catalog=[],
                           catalog_queue=CatalogQueue(tmp_path))


@pytest.mark.asyncio
async def test_discovers_one_missing_branch_per_job_then_reports_current_without_product_reads(tmp_path):
    engine = make_engine(tmp_path)
    queue = engine.catalog_queue
    outer = Budget(7)
    token = current_budget.set(outer)
    try:
        first = await discovery.discover_globus_categories(engine)
        assert current_budget.get() is outer
    finally:
        current_budget.reset(token)
    assert first['status'] == 'categories_queued' and first['store_id'] == '901'
    assert first['scoped_branch_count'] == 2 and first['remaining_due'] == 1
    assert first['matched_zones'] == ['home'] and first['directory_checked'] is True
    assert first['request_budget'] == {'used': 6, 'limit': 7} and outer.used == 6
    assert [row['id'] for row in first['categories']] == [117, 21]
    assert first['menu']['read_scope_statuses'] == {
        'category_path': {'pending': 1}, 'promotion_group': {'pending': 1},
        'grouped_facet': {'grouped_facet_unverified': 1},
    }
    saved = queue.rows()
    assert all(row['unique_products_read'] == 0 and not row['seen_ids'] for row in saved)
    assert not any('price' in route for route, *_ in engine.transport.calls)
    second = await discovery.discover_globus_categories(engine)
    assert second['store_id'] == '902' and second['remaining_due'] == 0
    assert second['matched_zones'] == ['pokra'] and second['scoped_branch_count'] == 2
    saved_after = queue.rows()
    engine.catalog_queue = CatalogQueue(tmp_path)
    third = await discovery.discover_globus_categories(engine)
    assert third['status'] == 'discovery_current' and third['remaining_due'] == 0
    assert third['request_budget']['used'] == 1
    assert third['next_due_at'] > time.time() + discovery.MENU_MAX_AGE - 60
    assert queue.rows() == saved_after
    assert [route for route, *_ in engine.transport.calls].count('directories/stores') == 3
    assert len(engine.transport.calls) == 13


@pytest.mark.asyncio
async def test_same_branch_in_both_zones_registered_once_and_outside_directory_not_queued(tmp_path):
    engine = make_engine(tmp_path)
    config = deepcopy(ZONES)
    config['pokra'].update(latitude=55.8, longitude=37.7)
    (tmp_path / 'location.json').write_text(json.dumps(config))
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'categories_queued' and result['scoped_branch_count'] == 1
    assert result['matched_zones'] == ['home', 'pokra'] and result['remaining_due'] == 0
    assert {row['state']['store']['id'] for row in engine.catalog_queue.rows()} == {'901'}


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [None, {}, {'home': ZONES['home']},
    {**ZONES, 'pokra': {'address': 'Контрольная точка'}},
    {**ZONES, 'pokra': {**ZONES['pokra'], 'latitude': True}},
    {**ZONES, 'pokra': {**ZONES['pokra'], 'latitude': float('nan')}},
    {**ZONES, 'pokra': {**ZONES['pokra'], 'longitude': 999}},
    {**ZONES, 'pokra': {**ZONES['pokra'], 'radius_m': '500'}},
])
async def test_requires_both_explicit_runtime_zones_before_http(tmp_path, bad):
    engine = make_engine(tmp_path, configured=False)
    if bad is not None:
        (tmp_path / 'location.json').write_text(json.dumps(bad))
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'zones_not_configured'
    assert result['request_budget']['used'] == 0 and not engine.transport.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['source', 'channel', 'busy', 'queue_backoff', 'worker_backoff'])
async def test_no_requests_when_policy_busy_or_cooldown_forbids_discovery(tmp_path, monkeypatch, mode):
    engine = make_engine(tmp_path)
    if mode == 'source':
        monkeypatch.setattr(discovery, 'source_policy', lambda *args: {'search_allowed': True, 'scheduled_discovery': False})
    elif mode == 'channel':
        monkeypatch.setattr(discovery, 'sales_scope_allowed', lambda *args: False)
    elif mode == 'busy':
        engine.search_lock.busy = True
    elif mode == 'queue_backoff':
        engine.catalog_queue.pause_source('globus', time.time()+900)
    else:
        (tmp_path / 'background-maintenance.json').write_text(json.dumps({'source_paused_until': {'globus': time.time()+900}}))
    result = await discovery.discover_globus_categories(engine, idle_only=True)
    assert result['status'] == {'source':'excluded_source', 'channel':'excluded_channel', 'busy':'busy'}.get(mode, 'backoff')
    assert not engine.transport.calls and result['request_budget']['used'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('route', ['directories/stores', 'header'])
@pytest.mark.parametrize('status,code', [(403, 'http_forbidden'), (429, 'rate_limited')])
async def test_access_refusal_keeps_actual_http_and_longer_retry_after_then_stops(tmp_path, route, status, code):
    engine = make_engine(tmp_path)
    engine.transport.fail_route, engine.transport.fail_status = route, status
    before = time.time()
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == code and result['http_status'] == status
    assert result['retry_after'] >= before + 1200
    assert engine.catalog_queue.source_retry_after('globus') == result['retry_after']
    assert not engine.catalog_queue.rows() and not engine.catalog_queue.globus_menu_timestamps()
    assert 'private response' not in str(result)
    calls = len(engine.transport.calls)
    assert engine.transport.calls[-1][0] == route
    next_result = await discovery.discover_globus_categories(engine)
    assert next_result['status'] == 'backoff' and len(engine.transport.calls) == calls


@pytest.mark.asyncio
async def test_budget_stop_does_not_become_http_or_source_cooldown(tmp_path):
    engine = make_engine(tmp_path)
    engine.transport.fail_route, engine.transport.fail_budget = 'header', True
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'request_budget' and 'http_status' not in result and 'retry_after' not in result
    assert engine.catalog_queue.source_retry_after('globus') == 0 and not engine.catalog_queue.rows()


@pytest.mark.asyncio
async def test_wrong_native_post_context_does_not_publish_menu_or_prices(tmp_path):
    engine = make_engine(tmp_path)
    engine.transport.wrong_after = True
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'globus_context_unverified' and result['store_id'] == '901'
    assert result['failure_scope'] == 'branch'
    assert result['remaining_due'] == 2 and 'http_status' not in result
    assert not engine.catalog_queue.globus_menu_timestamps() and not engine.catalog_queue.rows()


@pytest.mark.asyncio
async def test_manual_subset_is_due_and_auto_keeps_its_generation_while_adding_groups(tmp_path):
    engine = make_engine(tmp_path)
    report = await inspect_navigation(engine.transport, '901')
    req = SearchRequest(query='категория', location=ZONES['home'], sources=['globus'])
    store = store_model('901', report['store_name'], report['store_address'],
                        report['store_latitude'], report['store_longitude'], req)
    engine.catalog_queue.register_globus_categories(req, store, report, [PATH])
    prior, = engine.catalog_queue.rows()
    assert engine.catalog_queue.globus_menu_timestamps() == {}
    engine.transport.calls.clear()
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'categories_queued' and result['store_id'] == '901'
    assert result['request_budget']['used'] == len(engine.transport.calls) == 6
    assert [route for route, *_ in engine.transport.calls].count('directories/stores') == 1
    assert {row['state']['globus_category'].get('scope', 'category_path') for row in engine.catalog_queue.rows()} == {
        'category_path', 'promotion_group',
    }
    assert engine.catalog_queue.get(prior['id']) == prior
    assert set(engine.catalog_queue.globus_menu_timestamps()) == {'901'}


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['duplicate', 'missing_coordinates', 'bool_coordinates', 'empty'])
async def test_unverified_directory_is_not_mistaken_for_no_nearby_stores(tmp_path, bad):
    engine = make_engine(tmp_path)
    rows = engine.transport.directory['data']['stores']
    if bad == 'duplicate':
        rows.append(deepcopy(rows[0]))
    elif bad == 'missing_coordinates':
        rows[-1].pop('location')
    elif bad == 'bool_coordinates':
        rows[-1]['location']['latitude'] = True
    else:
        rows.clear()
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] in {'globus_directory_unverified', 'globus_store_not_verified'}
    assert result['directory_checked'] is False and len(engine.transport.calls) == 1
    assert not engine.catalog_queue.rows()


@pytest.mark.asyncio
async def test_explicit_no_nearby_stores_uses_one_read_and_never_selects_fallback_hypermarket(tmp_path):
    engine = make_engine(tmp_path)
    engine.transport.directory['data']['stores'] = [native_store(903, 55.9, 37.9)]
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'no_nearby_stores' and result['scoped_branch_count'] == result['remaining_due'] == 0
    assert result['directory_checked'] is True and result['request_budget']['used'] == 1
    assert not engine.catalog_queue.rows()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['geometry', 'zones'])
async def test_rechecks_geometry_and_live_configuration_before_atomic_registration(tmp_path, monkeypatch, change):
    engine = make_engine(tmp_path)
    original = discovery.inspect_navigation

    async def changed(*args, **kwargs):
        report = await original(*args, **kwargs)
        if change == 'geometry':
            report['store_latitude'] += .1
        else:
            (tmp_path / 'location.json').unlink()
        return report

    monkeypatch.setattr(discovery, 'inspect_navigation', changed)
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == {'geometry':'globus_navigation_context_changed', 'zones':'zones_changed'}[change]
    assert result['remaining_due'] == 2 and not engine.catalog_queue.rows()


@pytest.mark.asyncio
async def test_branch_pause_allows_another_due_store_and_all_paused_returns_earliest_retry(tmp_path):
    engine = make_engine(tmp_path)
    until = time.time() + 900
    paused = {'globus:901': until}
    file = tmp_path / 'background-maintenance.json'
    file.write_text(json.dumps({'branch_paused_until': paused}))
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'categories_queued' and result['store_id'] == '902'
    assert result['remaining_due'] == 1
    # Make the just-registered branch due again, then pause both branches.
    with sqlite3.connect(engine.catalog_queue.path) as db:
        db.execute('UPDATE globus_menus SET observed=?', (time.time()-discovery.MENU_MAX_AGE-60,))
    paused['globus:902'] = until + 600
    file.write_text(json.dumps({'branch_paused_until': paused}))
    before = len(engine.transport.calls)
    result = await discovery.discover_globus_categories(engine)
    assert result['status'] == 'backoff' and result['retry_after'] == until
    assert result['remaining_due'] == 2 and result['scoped_branch_count'] == 2
    assert len(engine.transport.calls) == before + 1 and 'store_id' not in result
