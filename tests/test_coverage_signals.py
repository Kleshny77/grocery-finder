from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_progress import CatalogProgress
from grocery.coverage_journal import CoverageJournal
from grocery.coverage_signals import report
from grocery.models import Offer, SearchRequest, SourceResult
from grocery.promotion_scan import install
from tests.test_catalog_generations import CLOCK, STORE, full, prepare, row, stamp


def test_depth_incident_reuses_id_until_a_comparable_recovery(tmp_path):
    progress = CatalogProgress(tmp_path)
    store = STORE.model_dump()

    def record(size, minute, *, end=True, channel='dixy_web_store'):
        progress.record('dixy', store, channel, '', map(str, range(size)),
                        total=size if end else 40, next_offset=None if end else size,
                        complete=end, observed_at=(CLOCK+timedelta(minutes=minute)).timestamp())

    record(40, 0)
    record(6, 1, end=False)
    assert not report(progress.path, {})['signals']
    record(10, 2, channel='edadeal')
    assert not report(progress.path, {})['signals']
    record(12, 3)
    first, = report(progress.path, {})['signals']
    assert first['kind'] == 'depth_drop' and first['details'] == {'previous_unique_skus':40,'unique_skus':12}
    record(13, 4)
    again, = report(progress.path, {})['signals']
    assert again['id'] == first['id'] and again['opened_at'] == stamp(3)
    assert again['last_observed_at'] == stamp(4)
    record(40, 5)
    assert not report(progress.path, {})['signals']
    assert report(progress.path, {}, include_resolved=True)['signals'][0]['resolved_at'] == stamp(5)
    record(12, 6)
    assert report(progress.path, {})['signals'][0]['id'] != first['id']


def test_confirmed_price_share_is_compared_separately_for_the_same_branch_and_scope(tmp_path):
    snapshots, generations = prepare(tmp_path)

    def publish(missing, minute):
        rows = [row(str(i),price=None if i<missing else 50) for i in range(25)]
        rows += [dict(row(str(i),price=None),price_state='excluded_adult') for i in range(25,30)]
        sid = full(snapshots, rows, revision=f'v{minute}', minute=minute)
        assert generations.finish_snapshot(sid)['status'] == 'accepted'

    publish(2, 0)
    publish(10, 1)
    first, = report(snapshots.path, {})['signals']
    assert first['kind'] == 'unknown_price_growth' and first['details']['sample_skus'] == 25
    assert first['details']['previous_unknown_prices'] == 2 and first['details']['unknown_prices'] == 10
    publish(11, 2)
    assert report(snapshots.path, {})['signals'][0]['id'] == first['id']
    publish(3, 3)
    assert not report(snapshots.path, {})['signals']


def test_price_staleness_is_per_channel_and_is_not_resolved_by_promotions(tmp_path):
    journal = CoverageJournal(tmp_path)
    p = tmp_path/'catalog-progress.sqlite3'

    def save(channel, minute):
        o = Offer(id='123', source='dixy', sales_channel=channel, name='Творог 200 г', price_rub=90,
                  store=STORE, fulfillment='pickup', store_context_verified=True, observed_at=stamp(minute))
        journal.record(SearchRequest(query='творог'), SourceResult(source='dixy', status='ok', offers=[o],
                                                                  observed_at=stamp(minute)))

    save('dixy_web_store', 0)
    save('edadeal', 1440)
    moment = CLOCK+timedelta(minutes=1441)
    stale, = report(p, journal.data, clock=moment)['signals']
    assert stale['channel'] == 'dixy_web_store' and stale['kind'] == 'price_stale'
    assert stale['opened_at'] == stamp(1440) and stale['last_observed_at'] == stamp()
    assert report(p, journal.data, clock=moment+timedelta(minutes=1))['signals'][0]['id'] == stale['id']
    save('dixy_web_store', 1441)
    assert report(p, journal.data, clock=moment)['signals'] == []


def test_old_excluded_incidents_stay_on_disk_without_entering_the_report(tmp_path):
    import json
    import sqlite3
    from grocery.coverage_signals import tables

    path=tmp_path/'catalog-progress.sqlite3'
    common={'store_id':'123','opened_at':stamp(),'resolved_at':None}
    rows=[dict(common,id='eda',source='pyaterochka',channel='yandex_eda'),
          dict(common,id='all-metro',source='metro',channel='direct'),
          dict(common,id='retail',source='pyaterochka',channel='direct')]
    with sqlite3.connect(path) as db:
        tables(db)
        db.executemany('INSERT INTO coverage_signal_incidents VALUES(?,?,?)',
                        [(row['id'],'reading_failed',json.dumps(row)) for row in rows])
    assert [row['id'] for row in report(path,{},include_resolved=True)['signals']]==['retail']
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM coverage_signal_incidents').fetchone()==(3,)


@pytest.mark.asyncio
async def test_quarantined_snapshot_is_visible_through_read_only_signals_endpoint(tmp_path):
    snapshots, generations = prepare(tmp_path)
    baseline = full(snapshots,[row(str(i)) for i in range(30)])
    generations.finish_snapshot(baseline)
    invalid = snapshots.start('magnit', STORE.model_dump(), 'magnit_in_store', {}, 40)
    decision = generations.finish_snapshot(invalid, 'catalog_schema_invalid')
    assert decision['status'] == 'quarantined'
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            response = await client.get('/api/coverage-signals')
            assert response.status_code == 200
            signal, = response.json()['signals']
            assert signal['source'] == 'magnit' and signal['store_id'] == STORE.id
            assert signal['channel'] == 'magnit_in_store' and signal['reason'] == 'catalog_schema_invalid'
            assert (await client.get('/api/coverage-signals')).json()['signals'][0]['id'] == signal['id']
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_magnit_incomplete_category_tail_does_not_replace_baseline_or_report_sku_loss(tmp_path, monkeypatch):
    import json
    from contextlib import closing

    snapshots, generations = prepare(tmp_path)
    store = STORE.model_dump()
    category = {'id': 64047, 'title': 'Яйца'}
    scope = 'published_product_category'
    head = [row(str(sku)) for sku in range(1001, 1041)]

    def finish(tail_count, minute):
        observed_at = stamp(minute)
        monkeypatch.setattr('grocery.catalog_generations.now', lambda: observed_at)
        ident = snapshots.start('magnit', store, 'magnit_in_store', {}, 40,
                                scope=scope, category={**category, 'path': [category]})
        common = dict(store=store, channel='magnit_in_store', total=80, observed_at=observed_at,
                      category_echo=category)
        replay = {'category_id': category['id'], 'total': 80, 'ordered_sku_ids': [item['sku'] for item in head],
                  'observed_at': observed_at} if tail_count == 40 else None
        assert snapshots.record(ident, **common, offset=0, next_offset=40, rows=head)
        assert snapshots.record(ident, **common, offset=40, next_offset=None, category_head_replay=replay,
                                rows=[row(str(sku)) for sku in range(1041, 1041 + tail_count)])
        generations.finish_snapshot(ident)
        return ident

    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            async def signals(**params):
                response = await client.get('/api/coverage-signals', params=params)
                return response.raise_for_status().json()['signals']

            finish(40, 0)
            assert await signals() == []

            incomplete = finish(1, 1)
            snapshot = (await client.get(f'/api/catalog-snapshots/{incomplete}')).raise_for_status().json()
            assert snapshot['reached_tail'] and snapshot['unique_skus'] == 41
            assert snapshot['category_listing']['reported_total'] == 80
            assert snapshot['category_listing']['declared_count_matched'] is False
            incident, = await signals()
            assert incident['kind'] == 'reading_failed' and incident['reason'] == 'category_listing_incomplete'
            assert incident['scope'] == scope and incident['category_id'] == category['id']
            assert incident['opened_at'] == stamp(1)
            with closing(snapshots.connect()) as db:
                history, = db.execute('SELECT data FROM coverage_signal_series').fetchone()
            assert json.loads(history)['count'] == 80
            assert json.loads(history)['price_sample'] == {'count': 80, 'unknown': 0}

            finish(40, 2)
            assert await signals() == []
            closed, = await signals(include_resolved=True)
            assert closed['id'] == incident['id'] and closed['resolved_at'] == stamp(2)
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_dixy_section_denial_keeps_addressed_cards_and_category_depth_independent(tmp_path):
    from grocery.dixy_category_access import record_category_attempt
    from grocery.engine import Engine
    from tests.test_magnolia_category import category_api

    checked = datetime.now(timezone.utc) - timedelta(hours=2)
    url = 'https://dixy.ru/catalog/molochnye-produkty-yaytsa/tvorog/'
    address = 'Москва, Контрольная улица, д. 2'
    evidence = {
        'source': 'dixy', 'store_id': '1291', 'official_branch_address': address, 'category_url': url,
        'started_at': (checked - timedelta(seconds=5)).isoformat(), 'ended_at': checked.isoformat(),
        'status': 'stopped', 'full_assortment_verified': False, 'category_initializers': 1,
        'control': {'returned_exact_articles': 1, 'matching_address': 1},
        'requests': [{'path': path, 'http_status': status} for path, status in (
            ('/ajax/ajax.php', 200), ('/ajax/json.php', 200),
            ('/catalog/molochnye-produkty-yaytsa/tvorog/', 200), ('/ajax/listing-json.php', 403),
        )],
    }
    progress = CatalogProgress(tmp_path)
    store = STORE.model_dump() | {'id': '1291', 'address': address}
    initial = progress.record('dixy', store, 'dixy_http_store', 'творог', ['200'],
                              scope='network_index_then_store_article_prices', total=3, next_offset=1)
    with pytest.raises(ValueError, match='dixy_category_context_unverified'):
        record_category_attempt(tmp_path, evidence | {'control': {'returned_exact_articles': 1, 'matching_address': 0}})
    with pytest.raises(ValueError, match='dixy_category_access_unverified'):
        record_category_attempt(tmp_path, evidence | {'requests': evidence['requests'][:-1]})
    record_category_attempt(tmp_path, evidence)
    record_category_attempt(tmp_path, evidence)
    assert progress.saved_pass('dixy', '1291', 'dixy_http_store', 'творог') == initial
    newer = evidence | {
        'ended_at':(checked + timedelta(minutes=5)).isoformat(),
        'status':'category_listing_context_not_published', 'category_initializers':0,
        'category_initializer_mentions':0, 'category_links':0, 'requests':evidence['requests'][:-1],
    }
    for wrong in ({'category_links':1}, {'category_initializer_mentions':1}, {'category_initializers':False},
                  {'requests':evidence['requests']}):
        with pytest.raises(ValueError,match='dixy_category_access_unverified'):
            record_category_attempt(tmp_path,newer | wrong)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            response = (await api.get('/api/catalog-progress?dixy_store_id=1291')).raise_for_status().json()
            other = (await api.get('/api/catalog-progress?dixy_store_id=1604')).raise_for_status().json()
            record_category_attempt(tmp_path,newer)
            record_category_attempt(tmp_path,evidence)
            latest = (await api.get('/api/catalog-progress?dixy_store_id=1291')).raise_for_status().json()
    finally:
        await engine.transport.close()
    denial, = response['dixy_category_access']
    assert denial['kind'] == 'reading_failed' and denial['reason'] == 'http_forbidden'
    assert denial['last_observed_at'] == evidence['ended_at']
    assert denial['details'] == {
        'category_url': url, 'store_address': address, 'category_page_http_status': 200,
        'list_http_status': 403, 'published_total_verified': False,
    }
    assert other['dixy_category_access'] == []
    search_pass, = response['passes']
    assert search_pass['unique_products_read'] == 1 and not search_pass['full_assortment_verified']
    current, = latest['dixy_category_access']
    assert current['id']==denial['id'] and current['opened_at']==denial['opened_at']
    assert current['reason']=='category_listing_context_not_published'
    assert current['last_observed_at']==newer['ended_at']
    assert current['details']=={k:v for k,v in denial['details'].items() if k!='list_http_status'}
    latest_pass, = latest['passes']
    for key in ('key','unique_products_read','total','scope','full_assortment_verified','catalog_field_coverage'):
        assert latest_pass[key]==search_pass[key]
    assert progress.saved_pass('dixy','1291','dixy_http_store','творог')==initial
