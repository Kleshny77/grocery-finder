from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import sqlite3
import time

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_generations import CatalogGenerations
from grocery.catalog_progress import CatalogProgress
from grocery.deep_catalog import CatalogSnapshots
from grocery.magnit_scan import CHANNEL, SORT, scan_snapshot
from grocery.models import Store
from grocery.promotion_scan import PromotionScanRequest, install
from ops.check_catalog_release import compare_release

STORE = Store(id='500', name='Магнит', address='Москва, Тестовая, 2', latitude=55.75, longitude=37.62)
CLOCK = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)


def stamp(minute=0):
    return (CLOCK + timedelta(minutes=minute)).isoformat()


def row(sku, *, price=50, store=STORE, offer_id=None):
    offer = None if price is None else {
        'id':offer_id or sku, 'name':f'Товар {sku}', 'price_rub':price, 'source':'magnit', 'sales_channel':CHANNEL,
        'store_context_verified':True, 'store':store.model_dump(),
    }
    return {'sku':sku, 'name':f'Товар {sku}', 'price_state':'priced' if offer else 'price_missing', 'offer':offer}


def prepare(runtime):
    snapshots = CatalogSnapshots(CatalogProgress(runtime).path)
    return snapshots, CatalogGenerations(snapshots)


def full(snapshots, rows, *, revision='v1', minute=0, store=STORE, schema=1):
    store_data = store.model_dump()
    ident = snapshots.start('magnit', store_data, CHANNEL, SORT, 40, revision=revision, schema=schema)
    assert snapshots.record(ident, store=store_data, channel=CHANNEL, offset=0, total=len(rows), next_offset=None,
                            rows=rows, observed_at=stamp(minute), source_revision=revision)
    return ident


def test_repeated_delta_and_revision_gap_require_new_full_snapshot(tmp_path):
    snapshots, generations = prepare(tmp_path)
    ident = full(snapshots, [row('1'), row('2'), row('3')])
    accepted = generations.finish_snapshot(ident)
    assert accepted['status'] == 'accepted'
    assert generations.finish_snapshot(ident) == accepted
    assert generations.apply_delta(snapshots.context(ident), change_id='delta-a', base_revision='v1',
        revision='v2', observed_at=stamp(1), changes=[{'kind':'removed','sku':'1'}])['unique_skus'] == 2

    delta = dict(change_id='delta-b', base_revision='v2', revision='v3', observed_at=stamp(2),
                 changes=[{'kind':'upsert', 'sku':'4', 'row':row('4', price=75)}])
    context = snapshots.context(ident)
    result = generations.apply_delta(context, **delta)
    assert generations.apply_delta(context, **delta) == result
    assert result['unique_skus'] == 3
    with pytest.raises(ValueError, match='catalog_delta_id_reused'):
        generations.apply_delta(context, **(delta | {'changes':[]}))

    missing = dict(change_id='skipped', base_revision='v4', revision='v5', observed_at=stamp(3),
                   changes=[{'kind':'removed', 'sku':'4'}])
    assert generations.apply_delta(context, **missing)['status'] == 'reconcile_required'
    current = generations.status(ident, '4')
    assert current['last_valid_generation']['revision'] == 'v3'
    assert current['last_valid_generation']['needs_reconciliation']
    assert current['sku_in_last_valid_generation']['last_price']['rub'] == 75
    late = missing | {'change_id':'late','base_revision':'v3','revision':'v4'}
    assert generations.apply_delta(context, **late)['reason'] == 'revision_gap'

    repair = full(snapshots, [row('2'), row('3')], revision='v5', minute=4)
    assert generations.finish_snapshot(repair)['status'] == 'accepted'
    assert not generations.status(repair)['last_valid_generation']['needs_reconciliation']
    assert generations.status(repair, '4')['sku_in_last_valid_generation']['membership'] == 'unknown'
    assert generations.status(repair, '1')['sku_in_last_valid_generation']['membership'] == 'removed'


def test_inconsistent_delta_total_rolls_back_removal_and_new_price(tmp_path):
    snapshots, generations = prepare(tmp_path)
    ident = full(snapshots, [row('1'), row('2')])
    generations.finish_snapshot(ident)
    outcome = generations.apply_delta(snapshots.context(ident), change_id='wrong-total', base_revision='v1',
      revision='v2', observed_at=stamp(1), reported_total=2, changes=[
          {'kind':'removed','sku':'1'}, {'kind':'upsert','sku':'2','row':row('2',price=150)}])
    assert outcome['reason'] == 'delta_total_mismatch'
    one = generations.status(ident, '1')
    assert one['last_valid_generation']['revision'] == 'v1'
    assert one['last_valid_generation']['needs_reconciliation']
    assert one['sku_in_last_valid_generation']['membership'] == 'present'
    assert generations.status(ident, '2')['sku_in_last_valid_generation']['last_price']['rub'] == 50


def test_delta_count_tracks_membership_transitions(tmp_path):
    snapshots, generations = prepare(tmp_path)
    ident = full(snapshots, [row('1'), row('2'), row('3')])
    assert generations.finish_snapshot(ident)['status'] == 'accepted'
    context = snapshots.context(ident)
    first = generations.apply_delta(context, change_id='first', base_revision='v1', revision='v2',
        observed_at=stamp(1), reported_total=2, changes=[
            {'kind':'removed', 'sku':'1'}, {'kind':'removed', 'sku':'4'}, {'kind':'unavailable', 'sku':'5'},
            {'kind':'upsert', 'sku':'2', 'row':row('2', price=75)},
        ])
    assert first['status'] == 'accepted' and first['unique_skus'] == 2
    second = generations.apply_delta(context, change_id='second', base_revision='v2', revision='v3',
        observed_at=stamp(2), reported_total=4, changes=[
            {'kind':'upsert', 'sku':'1', 'row':row('1')}, {'kind':'seasonal', 'sku':'3'},
            {'kind':'removed', 'sku':'4'}, {'kind':'upsert', 'sku':'5', 'row':row('5')},
        ])
    assert second['status'] == 'accepted' and second['unique_skus'] == 4
    assert generations.status(ident)['last_valid_generation']['unique_skus'] == 4
    present = {sku for sku in ('1', '2', '3', '4', '5')
               if generations.status(ident, sku)['sku_in_last_valid_generation']['membership'] == 'present'}
    assert present == {'1', '2', '3', '5'}


def test_suspicious_exports_are_sealed_without_replacing_the_latest_valid_generation(tmp_path):
    snapshots, generations = prepare(tmp_path)
    baseline = full(snapshots, [row(str(sku)) for sku in range(24)])
    assert generations.finish_snapshot(baseline)['status'] == 'accepted'
    dropped = full(snapshots, [row('1'), row('2')], revision='v2', minute=1)
    assert generations.finish_snapshot(dropped)['reason'] == 'sku_count_dropped'
    assert generations.status(dropped)['last_valid_generation']['observed_at'] == stamp()
    assert generations.status(dropped, '1')['sku_in_last_valid_generation']['last_price']['observed_at'] == stamp()

    changed_schema = full(snapshots, [row(str(sku)) for sku in range(24)], revision='v3', minute=2, schema=2)
    assert generations.finish_snapshot(changed_schema)['reason'] == 'source_schema_changed'
    changed_store = STORE.model_copy(update={'address':'Москва, Другая, 1', 'longitude':37.7})
    changed_context = full(snapshots, [row('1', store=changed_store)], revision='v4', minute=3, store=changed_store)
    assert generations.finish_snapshot(changed_context)['reason'] == 'branch_context_changed'
    assert generations.status(changed_context)['last_valid_generation'] is None
    assert generations.status(baseline)['last_valid_generation']['unique_skus'] == 24

    truncated_cursor = snapshots.start('magnit', STORE.model_dump(), CHANNEL, SORT, 40, revision='v5')
    with pytest.raises(ValueError, match='incomplete_tail'):
        snapshots.record(truncated_cursor, store=STORE.model_dump(), channel=CHANNEL, offset=0, total=41, next_offset=None,
                         rows=[row('30')], observed_at=stamp(4), source_revision='v5')

    with pytest.raises(ValueError, match='snapshot_sealed'):
        snapshots.record(baseline, store=STORE.model_dump(), channel=CHANNEL, offset=40, total=41, next_offset=None,
                         rows=[row('30')], observed_at=stamp(4), source_revision='v1')


def test_prices_require_verified_exact_sku_branch_and_channel(tmp_path):
    snapshots, _ = prepare(tmp_path)
    elsewhere = STORE.model_copy(update={'id':'501'})
    unknown = row('5')
    unknown['offer']['store_context_verified'] = False
    delivery = row('6')
    delivery['offer']['sales_channel'] = 'delivery'
    wrong_sku = row('7')
    wrong_sku['offer']['catalog_product_id'] = '8'
    ident = full(snapshots, [row('1'), row('2', price=None), row('3', offer_id='30'),
                             row('4', store=elsewhere), unknown, delivery, wrong_sku])
    catalog = snapshots.manifest(ident, clock=CLOCK)
    assert catalog['unique_skus'] == 7 and catalog['price_states']['priced'] == 6
    assert catalog['verified_priced_skus'] == catalog['freshness']['price']['fresh'] == 1
    assert snapshots.trace(ident, '1', clock=CLOCK)['state'] == 'comparable_price'
    assert snapshots.trace(ident, '2', clock=CLOCK)['state'] == 'no_comparable_price'
    for sku in ['3', '4', '5', '6', '7']:
        assert snapshots.trace(ident, sku, clock=CLOCK)['state'] == 'price_context_unverified'


def test_only_explicit_removal_drops_catalog_membership(tmp_path):
    snapshots, generations = prepare(tmp_path)
    ident = full(snapshots, [row(str(i)) for i in range(1, 6)])
    generations.finish_snapshot(ident)
    outcome = generations.apply_delta(snapshots.context(ident), change_id='lifecycle', base_revision='v1',
        revision='v2', observed_at=stamp(1), changes=[
            {'kind':'seasonal','sku':'1'}, {'kind':'unavailable','sku':'2'},
            {'kind':'read_error','sku':'3'}, {'kind':'unknown','sku':'4'}, {'kind':'removed','sku':'5'},
        ])
    assert outcome['unique_skus'] == 4
    for i, state in enumerate(['seasonal', 'unavailable', 'read_error', 'unknown', 'removed'], 1):
        item = generations.status(ident, str(i))['sku_in_last_valid_generation']
        assert item['state'] == state and item['state_observed_at'] == stamp(1)
        assert item['last_seen_at'] == stamp() and item['last_price']['observed_at'] == stamp()
        assert item['membership'] == ('removed' if i == 5 else 'present')


@pytest.mark.parametrize(('case', 'expected'), [
    ('same_coverage', set()),
    ('replaced_control', {'control_price_unproven'}),
    ('wrong_branch_price', {'control_price_unproven', 'depth_decreased'}),
    ('lower_depth', {'depth_decreased'}),
    ('lower_share', {'depth_share_decreased'}),
    ('unknown_denominator', {'published_catalog_unproven', 'snapshot_not_accepted', 'depth_decreased',
                             'control_price_unproven'}),
])
def test_release_check_compares_control_sku_and_does_not_mutate_archive(tmp_path, case, expected):
    snapshots, generations = prepare(tmp_path)
    baseline = full(snapshots, [row('1'), row('2'), row('3')])
    assert generations.finish_snapshot(baseline)['status'] == 'accepted'
    if case == 'unknown_denominator':
        candidate = snapshots.start('magnit', STORE.model_dump(), CHANNEL, SORT, 40)
    else:
        rows = [row('1'), row('2'), row('3')]
        if case == 'replaced_control':
            rows[0] = row('4')
        elif case == 'wrong_branch_price':
            rows[0] = row('1', store=STORE.model_copy(update={'id':'501'}))
        elif case == 'lower_depth':
            rows.pop()
        elif case == 'lower_share':
            rows.append(row('4', price=None))
        candidate = full(snapshots, rows, revision='v2', minute=1)
        assert generations.finish_snapshot(candidate)['status'] == 'accepted'

    original = snapshots.path.read_bytes()
    reader = CatalogSnapshots(snapshots.path, read_only=True)
    result = compare_release(reader, baseline, reader, candidate, ['1'])
    assert snapshots.path.read_bytes() == original
    assert {issue['reason'] for issue in result['issues']} == expected
    assert result['status'] == ('blocked' if expected else 'passed')
    if case == 'replaced_control':
        assert result['baseline']['unique_skus'] == result['candidate']['unique_skus'] == 3
        assert result['issues'][0]['state'] == 'not_observed_in_snapshot'
    if case == 'wrong_branch_price':
        assert result['issues'][-1]['state'] == 'price_context_unverified'
    if case == 'unknown_denominator':
        assert result['candidate']['reported_total'] is None


def test_release_check_notices_category_depth_drop_with_same_total(tmp_path):
    snapshots, generations = prepare(tmp_path)

    def publish(minute, second_category):
        store = STORE.model_dump()
        revision = f'v{minute}'
        ident = snapshots.start('magnit', store, CHANNEL, SORT, 40, revision=revision)
        assert snapshots.record(ident, store=store, channel=CHANNEL, offset=0, total=2, next_offset=None,
                                rows=[row('1') | {'category_ids':['dairy']},
                                      row('2') | {'category_ids':[second_category]}],
                                observed_at=stamp(minute), source_revision=revision, category_counts={'dairy':1,'meat':1})
        assert generations.finish_snapshot(ident)['status'] == 'accepted'
        return ident

    baseline = publish(0, 'meat')
    candidate = publish(1, 'dairy')
    result = compare_release(snapshots, baseline, snapshots, candidate, ['1'])
    assert result['status'] == 'blocked'
    assert result['issues'] == [{'reason':'category_depth_decreased', 'category':'meat', 'before':1, 'after':0}]


@pytest.mark.asyncio
async def test_magnit_scan_quarantines_schema_break_and_exposes_head_through_api(tmp_path):
    snapshots, generations = prepare(tmp_path)
    ident = full(snapshots, [row('1')])
    generations.finish_snapshot(ident)
    depth = CatalogProgress(tmp_path)

    class StoreReader:
        async def post(self, path, body):
            return {'items': [{'unexpected':True}], 'pagination': 'wrong'}

    req = PromotionScanRequest(source='magnit', store_ids=['500'], record_snapshot=True)
    result = await scan_snapshot(StoreReader(), depth, req, [(STORE,'1')], time.monotonic()+3)
    snapshot = result['snapshot']
    assert snapshot['snapshot_decision']['reason'] == 'catalog_schema_invalid'
    assert snapshot['last_valid_generation']['generation_id'] == ident
    assert snapshot['unique_skus'] == 0

    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get(f"/api/catalog-snapshots/{snapshot['id']}", params={'sku':'1'})
        assert response.status_code == 200
        assert response.json()['state'] == 'not_observed_in_snapshot'
        assert response.json()['sku_in_last_valid_generation']['last_seen_at'] == stamp()
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_old_unversioned_scan_does_not_read_todays_tail(tmp_path):
    snapshots, _ = prepare(tmp_path)
    ident = snapshots.start('magnit', STORE.model_dump(), CHANNEL, SORT, 40)
    with sqlite3.connect(snapshots.path) as db:
        past = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        db.execute('UPDATE deep_snapshots SET started_at=? WHERE id=?', (past, ident))

    class StoreReader:
        async def post(self, path, body):
            pytest.fail('A new generation must be started before sending another request')

    req = PromotionScanRequest(source='magnit', store_ids=['500'], record_snapshot=True, snapshot_id=ident)
    result = await scan_snapshot(StoreReader(), CatalogProgress(tmp_path), req, [(STORE,'1')], time.monotonic()+3)
    assert result['stop_reason'] == 'unversioned_continuation_expired'
    assert result['snapshot']['snapshot_decision']['status'] == 'quarantined'


@pytest.mark.parametrize(('lost_field','metric'), [
    ('verified_name','exact_name'),('photo_observation','working_photo'),('nutrition','full_kbju'),
])
def test_release_check_rejects_lost_exact_fields_even_with_the_same_catalog_counters(tmp_path,lost_field,metric):
    snapshots, generations = prepare(tmp_path)
    product = row('1') | {'availability':'available','known_nutrition':True}
    baseline = full(snapshots,[product])
    candidate = full(snapshots,[product],revision='v2',minute=1)

    detail = {'state':'verified','verified_name':product['name'],
              'nutrition':{'basis':'100g','kcal':100,'protein':5,'fat':3,'carbs':10},
              'photo_observation':{'state':'working','url':'https://images-foodtech.magnit.ru/test.webp',
                                   'sha256':'a'*64,'mime':'image/webp','checked_at':stamp()}}
    snapshots.record_detail(baseline,'1',detail,stamp())
    altered = {key:value for key,value in detail.items() if key!=lost_field}
    snapshots.record_detail(candidate,'1',altered,stamp(1))
    for ident in (baseline,candidate):
        assert generations.finish_snapshot(ident)['status']=='accepted'

    result = compare_release(snapshots,baseline,snapshots,candidate,['1'])
    assert result['status']=='blocked'
    for field in ('unique_skus','reported_total','verified_priced_skus','availability_observed_skus',
                  'nutrition_observed_skus'):
        assert result['baseline'][field]==result['candidate'][field]==1
    assert {issue['field'] for issue in result['issues'] if issue['reason']=='depth_decreased'} >= {
        metric,'complete_card'}
