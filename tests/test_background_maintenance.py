from datetime import datetime, timezone
import json
import time

import httpx
import pytest

from grocery import background_maintenance
from grocery.background_maintenance import catalog_tick, home_prices, oldest_branch, poll_fresh_access, read_status, scan_magnit_tick, select_cursor, unpriced_branch
from grocery.deal_watch import Ledger, scheduled_run_due
from grocery.models import Location


@pytest.fixture
def home_area(monkeypatch):
    location = Location(address='Тестовая зона', latitude=10.0, longitude=20.0,
                        radius_m=2000, source='fixture')
    monkeypatch.setattr(background_maintenance, 'location_for', lambda: location)
    return location


def test_job_storage_samples_once_per_moscow_day_and_ignores_non_job_databases(tmp_path):
    from grocery.background_maintenance import sample_job_storage

    database = tmp_path / 'search-jobs.sqlite3'
    database.write_bytes(b'123')
    (tmp_path / 'search-jobs.sqlite3-wal').write_bytes(b'45678')
    (tmp_path / 'wishlist.sqlite3').write_bytes(b'ignored')
    before_midnight = datetime(2026, 12, 2, 20, 59, tzinfo=timezone.utc).timestamp()
    state = {}

    sample_job_storage(tmp_path, state, before_midnight)
    database.write_bytes(b'123456')
    sample_job_storage(tmp_path, state, before_midnight + 10)
    sample_job_storage(tmp_path, state, before_midnight + 70)

    samples = state['job_storage_samples']
    assert samples['2026-12-02']['bytes_by_database'] == {'search-jobs.sqlite3': 8}
    assert samples['2026-12-03']['total_bytes'] == 11


def test_scheduled_catchup_waits_then_skips_a_completed_moscow_day():
    before_grace = datetime(2026, 12, 2, 7, 14, tzinfo=timezone.utc)
    after_grace = datetime(2026, 12, 2, 7, 15, tzinfo=timezone.utc)
    assert not scheduled_run_due(None, before_grace, grace_minutes=15)
    assert scheduled_run_due(None, after_grace, grace_minutes=15)
    last = {'started_at': '2026-12-02T10:00:00+03:00', 'finished_at': '2026-12-02T10:08:00+03:00'}
    assert not scheduled_run_due({**last, 'status': 'partial'}, after_grace)
    assert not scheduled_run_due({**last, 'status': 'error'}, after_grace)
    assert scheduled_run_due({**last, 'status': 'error'}, after_grace.replace(minute=40))
    assert scheduled_run_due({**last, 'status': 'running', 'finished_at': None},
                             after_grace.replace(minute=31))


def cursor(source, key, *, retry_after=0):
    return {'source': source, 'id': key, 'status': 'pending', 'retry_after': retry_after,
            'last_attempt': time.time(), 'state': {'store': {'id': key, 'distance_m': 200}}}


def price_example(stamp, channel='magnit_in_store'):
    return {'id':'sample','name':'Молоко 1 л','observed_at':stamp,'sales_channel':channel,
            'price_rub':100,'price_is_reference_only':False}


def test_selection_favors_stale_branch_and_skips_blocked_source():
    now = time.time()
    rows = [cursor('perekrestok', '1'), cursor('dixy', '2'), cursor('dixy', '3', retry_after=now+100),
            cursor('dixy', '4')]
    journal = {'dixy:2': {'source':'dixy','last_price_example':price_example(datetime.now(timezone.utc).isoformat(),'dixy_web_store')}}
    assert select_cursor(rows, {'perekrestok': now+100}, journal, now=now)['id'] == '4'
    assert select_cursor(rows, {'perekrestok': now+100}, journal, now=now, cursor_cooldowns={'4': now+100})['id'] == '2'


def test_pokra_cursor_cannot_report_a_deal_as_near_home(home_area):
    pokra = {'id': 'center', 'store': {'latitude': home_area.latitude,
                                       'longitude': home_area.longitude + 1, 'distance_m': 20}}
    home = {'id': 'home', 'store': {'latitude': home_area.latitude,
                                     'longitude': home_area.longitude, 'distance_m': 9000}}
    match, = home_prices([pokra, home])
    assert match['id'] == 'home' and match['store']['distance_m'] < 20


def test_stale_branch_probe_uses_home_coordinates_and_skips_recent_attempts(home_area):
    now = datetime(2026, 12, 2, 11, tzinfo=timezone.utc).timestamp()
    home = {'latitude': home_area.latitude, 'longitude': home_area.longitude, 'address': home_area.address}
    stale = {'source':'magnit','store_id':'123','store':home,
             'last_price_example':price_example('2026-11-25T10:00:00+00:00')}
    branches = {'old': stale, 'nearer': {**stale, 'last_price_example': {
        **stale['last_price_example'], 'observed_at': '2026-11-27T10:00:00+00:00'}},
        'outside': {**stale, 'store': {**home, 'longitude': home_area.longitude + 1}},
        'deferred': {**stale, 'source': 'ermolino'}}
    assert oldest_branch(branches, {}, set(), now=now) == stale
    assert oldest_branch(branches, {'old': now-20}, set(), now=now) == branches['nearer']
    assert oldest_branch(branches, {}, {'magnit'}, now=now) is None


def test_stale_branch_refresh_rotates_sources_without_skipping_cooldown(home_area):
    now = datetime(2026, 12, 2, 11, tzinfo=timezone.utc).timestamp()
    home = {'latitude': home_area.latitude, 'longitude': home_area.longitude, 'address': home_area.address}
    dixy = {'source': 'dixy', 'store_id': '1354', 'store': home,
            'last_price_example': price_example('2026-11-25T10:00:00+00:00', 'dixy_web_store')}
    newer_dixy = {**dixy, 'store_id': '1314',
                  'last_price_example': price_example('2026-11-26T10:00:00+00:00', 'dixy_web_store')}
    lenta = {'source': 'lenta', 'store_id': '382', 'store': home,
             'last_price_example': price_example('2026-11-28T10:00:00+00:00', 'lenta_online_pickup')}
    branches = {'dixy:1354': dixy, 'dixy:1314': newer_dixy, 'lenta:382': lenta}
    attempts = {'dixy:1291': now - 60}

    assert oldest_branch(branches, {}, set(), now=now) is dixy
    assert oldest_branch(branches, attempts, set(), now=now) is lenta
    assert oldest_branch(branches, attempts, set(), now=now, prefer_direct=True) is dixy
    assert oldest_branch(branches, attempts, set(), now=now, prefer_direct=False) is lenta
    assert oldest_branch(branches, attempts, {'lenta'}, now=now, prefer_direct=False) is dixy
    attempts['dixy:1354'] = now - 20
    assert oldest_branch(branches, attempts, {'lenta'}, now=now) is newer_dixy


def test_stale_branch_probe_revisits_an_expired_offer_before_daily_refresh(home_area):
    now = datetime(2026, 12, 2, 11, tzinfo=timezone.utc).timestamp()
    home = {'latitude': home_area.latitude, 'longitude': home_area.longitude, 'address': home_area.address}
    sample = price_example('2026-12-02T09:00:00+00:00')
    baseline = {'source':'magnit','store_id':'123','store':home,'last_price_example':sample}
    expired = {**baseline, 'last_price_example': {**sample, 'price_valid_until': '2026-12-02T10:00:00+00:00'}}
    bundle = {**baseline, 'last_price_example': {
        **sample, 'quantity_promotion': {'valid_until': '2026-12-02T10:30:00+00:00'}}}
    branches = {'old': expired, 'nearer': bundle, 'fresh': baseline}
    assert oldest_branch(branches, {}, set(), now=now) is expired
    assert oldest_branch(branches, {'old': now-20}, set(), now=now) is bundle
    assert oldest_branch({'fresh': baseline}, {}, set(), now=now) is None


def test_stale_branch_probe_uses_direct_history_even_if_latest_promotion_is_newer(home_area):
    now = datetime(2026,12,2,11,tzinfo=timezone.utc).timestamp()
    store = {'latitude':home_area.latitude,'longitude':home_area.longitude,'address':home_area.address}
    promotion = price_example('2026-11-23T09:00:00+00:00','edadeal')
    direct = price_example('2026-11-29T09:00:00+00:00','dixy_web_store')
    promo_only = {'source':'dixy','store_id':'edadeal:known','store':store,'last_price_example':promotion}
    unknown = {**promo_only,'store_id':'1777','last_price_example':{**promotion,'sales_channel':'direct',
               'catalog_scope':'published_offers'}}
    verified = {**promo_only,'store_id':'1778','last_direct_price_example':direct,
                'last_price_example':{**promotion,'observed_at':'2026-12-02T10:00:00+00:00'}}
    from grocery.background_maintenance import branch_refresh_sample

    assert branch_refresh_sample(promo_only, now=now) == (promotion, False)
    assert branch_refresh_sample(unknown, now=now) == (unknown['last_price_example'], False)
    assert branch_refresh_sample(verified, now=now) == (direct, True)
    assert oldest_branch({'hours':verified}, {}, set(), now=now) is verified


@pytest.mark.parametrize('price_readback', ['legacy_snapshot', 'saved_job', 'expired_snapshot'])
def test_branch_refresh_counts_only_fresh_observations_in_the_expected_channel(tmp_path, home_area, price_readback):
    from grocery.background_maintenance import refresh_branch

    now = time.time()
    observed = datetime.fromtimestamp(now - 3, timezone.utc).isoformat()
    store = {'id':'123','address':home_area.address,'latitude':home_area.latitude,'longitude':home_area.longitude}
    offer = {'id': 'fresh', 'source': 'magnit', 'sales_channel': 'magnit_in_store', 'fulfillment':'pickup',
             'store_context_verified': True, 'store': store, 'observed_at': observed, 'price_rub': 100}
    attempts = []
    observations = [offer, {**offer,'id':'cached','cache_hit':True},
                    {**offer,'id':'expired','price_valid_until':observed},
                    {**offer,'id':'other_channel','sales_channel':'direct'},
                    {**offer,'id':'other_branch','store':{'id':'456'}},
                    {**offer,'id':'same_id_wrong_address','store':{**store,'longitude':home_area.longitude+1}},
                    {**offer,'id':'pre_probe','observed_at':datetime.fromtimestamp(now - 30, timezone.utc).isoformat()}]

    class Ledger:
        def compare(self, offers, _wishes, *, check_wishes):
            assert not check_wishes
            attempts.extend(row['id'] for row in offers)

    def handle(request):
        assert request.method == 'GET'
        if request.url.path == '/api/search-jobs/saved':
            result = {'search_id': 'result', 'sources': [{'source': 'magnit', 'status': 'ok'}]}
            if price_readback == 'saved_job':
                result['branch_price_observations'] = observations
            return httpx.Response(200, json=result)
        if request.url.path == '/api/search/result/catalog-prices':
            assert price_readback != 'saved_job'
            if price_readback == 'expired_snapshot':
                return httpx.Response(404)
            return httpx.Response(200, json={'offers': observations})
        assert request.url.path == '/api/wishlist'
        return httpx.Response(200, json={'items': []})

    state = {'active_branch_refresh': {'job_id': 'saved', 'started_at': now - 10,
              'source': 'magnit', 'store_id': '123', 'sales_channel': 'magnit_in_store',
              'request': {'location': store, 'branch_price_only': True}}}
    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        refresh_branch(tmp_path,client,state,Ledger())
    result = state['last_branch_refresh']
    if price_readback == 'expired_snapshot':
        assert not attempts
        assert result['price_rows'] == 0
        assert result['reason'] == 'catalog_snapshot_expired'
    else:
        assert attempts == ['fresh']
        assert result['price_rows'] == result['direct_price_rows'] == 1
        assert result['unconfirmed_price_rows'] == 5


def test_branch_refresh_keeps_the_requested_store_outcome_without_a_price(tmp_path):
    from grocery.background_maintenance import refresh_branch

    stamp = datetime.now(timezone.utc).isoformat()
    branch_evidence = {'branches': [{'store_id':'1354','state':'offers','observed_at':stamp},
                                   {'store_id':'5224','state':'no_matches','observed_at':stamp}]}
    reply = {'search_id':'result','branch_price_observations':[],
             'sources':[{'source':'dixy','status':'partial','last_check':{'browser_evidence':branch_evidence}}]}
    active = {'job_id':'saved','started_at':time.time()-10,'source':'dixy','store_id':'5224',
              'probe_kind':'first_address_price','request':{'query':'хлеб','branch_price_only':True}}
    state = {'active_branch_refresh':active}

    def handle(request):
        assert request.url.path == '/api/search-jobs/saved'
        return httpx.Response(200,json=reply)

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        refresh_branch(tmp_path,client,state,object())
    outcome = state['last_branch_refresh']
    assert outcome['query'] == 'хлеб' and outcome['branch_state'] == 'no_matches'
    assert outcome['branch_observed_at'] == stamp and outcome['status'] == 'partial'
    assert outcome['price_rows'] == outcome['direct_price_rows'] == 0


def test_existing_pickup_branch_refresh_keeps_its_channel(tmp_path, home_area):
    from grocery.background_maintenance import branch_refresh_sample, refresh_branch

    now = time.time()
    stamp = datetime.fromtimestamp(now - 3, timezone.utc).isoformat()
    store = {'id': '123', 'address': home_area.address, 'latitude': home_area.latitude, 'longitude': home_area.longitude}
    channel = 'lenta_online_pickup'
    history = price_example('2026-11-25T10:00:00+00:00', channel)
    assert branch_refresh_sample({'source': 'lenta', 'store_id': store['id'], 'last_price_example': history},
                                 now=now) == (history, False)
    quote = {**price_example(stamp, channel), 'source': 'lenta', 'store': store,
             'fulfillment': 'pickup', 'store_context_verified': True}
    replies = {
        '/api/search-jobs/saved': {'search_id': 'result', 'sources': [{'source': 'lenta', 'status': 'ok'}]},
        '/api/search/result/catalog-prices': {'offers': [quote]},
        '/api/wishlist': {'items': []},
    }

    class Ledger:
        def compare(self, offers, _wishes, *, check_wishes):
            assert not check_wishes
            assert [item['sales_channel'] for item in offers] == [channel]

    active = {'job_id': 'saved', 'started_at': now - 10, 'source': 'lenta', 'store_id': store['id'],
              'sales_channel': channel, 'probe_kind': 'stale_price', 'request': {'location': store}}
    state = {'active_branch_refresh': active}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=replies[request.url.path]))
    with httpx.Client(base_url='http://testserver', transport=transport) as client:
        refresh_branch(tmp_path, client, state, Ledger())
    assert state['last_branch_refresh']['price_rows'] == 1
    assert state['last_branch_refresh']['direct_price_rows'] == 0
    assert state['last_stale_price_scope'] == 'existing_channel'


def test_unpriced_branch_probe_only_uses_known_eligible_retailer_ids():
    now = time.time()
    exact = {'id':'1660', 'source':'dixy', 'identity_status':'source_record',
             'latitude':55.79, 'longitude':37.78, 'address':'3-я Парковая, 22'}
    x5 = {**exact,'id':'3AFV','source':'pyaterochka'}
    stamp = datetime.fromtimestamp(now-60,timezone.utc).isoformat()
    raw = {'stores':[exact, x5, {**exact,'id':'osm:node:1','identity_status':'map_candidate'},
                     {**exact,'id':'1523','has_dated_price_example':True,'last_price_example':price_example(stamp,'dixy_web_store')},
                     {**exact,'id':'1520'}, {**exact,'id':'1518','identity_conflict':True}],
           'mandatory_progress':{'closed_exclusions':[{'source':'dixy','store_id':'1520'}]}}
    assert unpriced_branch(raw, {}, now=now)['store_id'] == '1660'
    retry = {'source_paused_until':{'dixy':now+60}}
    assert unpriced_branch(raw, retry, now=now)['store_id'] == '3AFV'
    retry['branch_refresh_attempts'] = {'pyaterochka:3AFV':now-20}
    assert unpriced_branch(raw, retry, now=now) is None


def test_first_price_probe_rotates_across_eligible_sources(home_area):
    now = time.time()
    dixy = {'id': '1660', 'source': 'dixy', 'identity_status': 'source_record',
            'latitude': home_area.latitude, 'longitude': home_area.longitude, 'address': home_area.address}
    x5 = {**dixy, 'id': '3AFV', 'source': 'pyaterochka'}
    data = {'stores': [dixy, x5], 'mandatory_progress': {'closed_exclusions': []}}
    state = {'branch_refresh_attempts': {'dixy:1354': now - 60}}

    assert unpriced_branch(data, state, now=now)['source'] == 'pyaterochka'
    state['branch_paused_until'] = {'pyaterochka:3AFV': now + 60}
    assert unpriced_branch(data, state, now=now)['source'] == 'dixy'


def test_promotional_alias_does_not_make_an_addressed_branch_priced():
    now = time.time()
    stamp = datetime.fromtimestamp(now-60,timezone.utc).isoformat()
    exact = {'id':'1660','source':'dixy','identity_status':'source_record','latitude':10,'longitude':20,'address':'Тестовая улица, 4'}
    alias = {**exact,'id':'edadeal:known','canonical_store_id':'1660','has_dated_price_example':True,
             'last_price_example':price_example(stamp,'edadeal')}
    raw = {'stores':[exact,alias],'mandatory_progress':{'closed_exclusions':[]}}
    assert unpriced_branch(raw,{},now=now)['store_id']=='1660'


def test_existing_job_is_recovered_without_another_start(tmp_path, home_area):
    class Ledger:
        def compare(self, offers, wishes, *, check_wishes):
            assert [o['id'] for o in offers] == ['sku']
            assert not check_wishes
            return {'new_deals': [{'event_id': 'event'}]}

    def handle(request):
        assert request.method == 'GET'
        if request.url.path == '/api/catalog-queue/jobs/job':
            return httpx.Response(200, json={'continuation': {'pages_read': 2}, 'search_id': 'result'})
        if request.url.path == '/api/search/result/catalog-prices':
            return httpx.Response(200, json={'offers': [
                {'id': 'sku', 'source': 'dixy', 'store_context_verified': True,
                 'store': {'id': 'branch', 'latitude': home_area.latitude, 'longitude': home_area.longitude}},
                {'id': 'other-branch', 'source': 'dixy', 'store': {'id': 'other'}, 'store_context_verified': True},
            ]})
        assert request.url.path == '/api/wishlist'
        return httpx.Response(200, json={'items': []})

    state = {'active_job': {'job_id': 'job', 'source': 'dixy', 'store_id': 'branch'}, 'source_paused_until': {}}
    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        catalog_tick(tmp_path, client, state, Ledger())
    saved = read_status(tmp_path)
    assert 'active_job' not in saved
    assert saved['last_batch']['pages_read'] == 2
    assert saved['last_batch']['new_deal_event_ids'] == ['event']


def test_retailer_access_failure_suspends_further_automatic_attempts(tmp_path):
    state = {'active_job': {'job_id': 'job', 'source': 'dixy'}, 'source_paused_until': {}}

    def handle(request):
        assert request.url.path == '/api/catalog-queue/jobs/job'
        return httpx.Response(200, json={'status': 'access_check', 'pages_read': 0})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        catalog_tick(tmp_path, client, state, None)
    assert read_status(tmp_path)['source_paused_until']['dixy'] > time.time()


def test_fourth_batch_retries_an_unpriced_dixy_card(tmp_path, monkeypatch):
    from grocery.catalog_queue import CatalogQueue
    row = {**cursor('dixy', 'retry'), 'status': 'complete', 'unresolved_ids': ['123']}
    row['state']['sales_channel'] = 'dixy_web_store'
    state = {'batches_started': 3}
    monkeypatch.setattr(CatalogQueue,'rows',lambda self:[cursor('perekrestok','next'),row])

    def handle(request):
        if request.method == 'POST':
            request_data = json.loads(request.content)
            assert request_data['queue_id'] == 'retry' and request_data['retry_prices']
            return httpx.Response(200, json={'job_id': 'job', 'status': 'running'})
        assert request.url.path == '/api/catalog-queue/jobs/job'
        return httpx.Response(200, json={'status': 'price_retry_finished', 'checked': 1, 'confirmed': 0, 'remaining': 1})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        catalog_tick(tmp_path, client, state, None)
    assert read_status(tmp_path)['last_batch']['price_retry'] == {'checked': 1, 'confirmed': 0, 'remaining': 1}


def test_queue_readiness_matches_scheduler_across_all_cooldowns():
    from grocery.catalog_queue import queue_status, scheduled_at

    now = time.time()
    rows = [cursor('dixy','shop'),cursor('perekrestok','query'),
            cursor('pyaterochka','network'),cursor('perekrestok','ready')]
    retry = {**cursor('dixy','price'),'status':'complete','unresolved_ids':['123'],
             'price_retry':{'checked_at':now-800}}
    retry['state']['sales_channel']='dixy_web_store'
    rows.append(retry)
    state={'source_paused_until':{'pyaterochka':now+100},'branch_paused_until':{'dixy:shop':now+10},
           'cursor_paused_until':{'query':now+20}}
    stats=queue_status(rows,state,now)
    assert (stats['ready'],stats['ready_price_retries'],stats['next_attempt_after']) == (1,0,now+10)
    best=select_cursor(rows,state['source_paused_until'],{},now=now,branch_cooldowns=state['branch_paused_until'],
                       cursor_cooldowns=state['cursor_paused_until'])
    assert best['id']=='ready'
    assert scheduled_at(retry,state,retry_prices=True)==now+100
    ready=queue_status(rows,state,now+101)
    assert (ready['ready'],ready['ready_price_retries'])==(4,1)


def test_magnit_background_resume_uses_the_same_scan_request_and_limits(tmp_path):
    observed = []
    def handle(request):
        if request.method=='POST':
            observed.append((request.headers['Idempotency-Key'],json.loads(request.content)))
            if len(observed)==1:
                raise httpx.ReadTimeout('response lost', request=request)
            return httpx.Response(200,json={'status':'running','job_id':'saved-magnit'})
        assert request.url.path.endswith('/saved-magnit')
        return httpx.Response(200,json={'status':'complete','next_store_offset':1,
            'branches':[{'store_id':'1','address':'Дом 1','scan':{'next_offset':39,'pages_read':1}}],'offers':[]})
    ledger=Ledger(tmp_path)
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        import pytest
        with pytest.raises(httpx.ReadTimeout):
            scan_magnit_tick(tmp_path,client,{},ledger)
        state=read_status(tmp_path)
        scan_magnit_tick(tmp_path,client,state,ledger)
    assert len(observed)==2 and observed[0]==observed[1]
    assert observed[1][1]['max_stores']==1 and observed[1][1]['max_requests']==36
    assert state['last_magnit_scan']['branches'][0]['scan']['pages_read']==1
    assert ledger.scan_position('magnit')['pages']==[{'id':'1','offset':39}]


def test_empty_publisher_result_keeps_retail_failure():
    import asyncio
    from grocery.eda import MultiCatalog
    from grocery.models import SearchRequest, SourceResult

    class Reader:
        def __init__(self, status, error_code):
            self.status, self.error_code = status, error_code

        async def search(self, request):
            return SourceResult(source='pyaterochka', status=self.status, error_code=self.error_code,
                                message='HTTP 403' if self.error_code else 'Акций нет')

    catalog = MultiCatalog('pyaterochka', Reader('network_blocked', 'access_check'), None, Reader('partial', None))
    result = asyncio.run(catalog.search(SearchRequest(query='творог', pyaterochka_store='37PB')))
    assert result.error_code == 'access_check'
    assert result.browser_evidence['direct_status'] == 'network_blocked'
    assert result.browser_evidence['channel_results'][0]['offer_count'] == 0


def test_fresh_probe_recovers_the_same_job_without_a_blocking_initial_poll(tmp_path):
    state = {'fresh_access_probe': {'job_id': 'probe'}}

    def handle(request):
        assert request.method == 'GET' and request.url.path == '/api/search-jobs/probe'
        assert request.url.params['wait_seconds'] == '0'
        return httpx.Response(200, json={'sources': [{'source': 'ozon_fresh', 'status': 'network_blocked',
                                                     'error_code': 'access_check'}]})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        poll_fresh_access(tmp_path, client, state)
    assert state['status'] == 'fresh_access_checked'
    assert state['fresh_access_probe']['reason'] == 'access_check'


def test_fresh_probe_keeps_the_same_start_when_the_response_is_lost(tmp_path):
    seen = []

    def handle(request):
        assert request.method == 'POST' and request.url.path == '/api/search-jobs/start'
        seen.append((request.headers['Idempotency-Key'], json.loads(request.content)))
        if len(seen) == 1:
            raise httpx.ReadTimeout('response lost', request=request)
        return httpx.Response(200, json={'job_id': 'same-result', 'sources': [{
            'source':'ozon_fresh','status':'partial','last_check':{'address_catalog_offer_count':3}}]})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        import pytest
        with pytest.raises(httpx.ReadTimeout):
            poll_fresh_access(tmp_path, client, {})
        state = read_status(tmp_path)
        poll_fresh_access(tmp_path, client, state)
    assert seen[0] == seen[1] and seen[0][1]['sources'] == ['ozon_fresh']
    assert state['fresh_access_probe']['address_prices'] == 3


def test_fresh_probe_can_restart_an_interrupted_job_at_the_next_tick(tmp_path):
    state = {'fresh_access_probe': {'job_id': 'probe'}}
    transport = httpx.MockTransport(lambda request: httpx.Response(200,
                                    json={'status':'error','stop_reason':'process_interrupted'}))
    with httpx.Client(base_url='http://testserver', transport=transport) as client:
        poll_fresh_access(tmp_path, client, state)
    assert 'fresh_access_probe' not in state and state['status'] == 'retry_next_tick'


def test_due_wishlist_recovers_lost_start_and_existing_job_without_duplicate(tmp_path):
    from grocery.background_maintenance import refresh_due_wishlist_prices

    attempts = []
    polls = []

    def handle(request):
        if request.method == 'POST':
            assert request.url.path == '/api/wishlist/refresh-due-prices'
            attempts.append(request.headers['Idempotency-Key'])
            if len(attempts) == 1:
                raise httpx.ReadTimeout('response lost', request=request)
            return httpx.Response(200, json={'status': 'running', 'job_id': 'same-result'})
        assert request.url.path == '/api/wishlist/jobs/same-result'
        polls.append(request.url.path)
        if len(polls) == 1:
            raise RuntimeError('maintenance stopped')
        return httpx.Response(200, json={'status': 'complete', 'check_summary': {
            'read': 1, 'price_read': 1, 'availability_read': 0}})

    with httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ReadTimeout):
            refresh_due_wishlist_prices(tmp_path, client, {})
        planned = read_status(tmp_path)
        assert planned['active_wishlist_price_refresh']['attempt_key'] == attempts[0]
        with pytest.raises(RuntimeError, match='maintenance stopped'):
            refresh_due_wishlist_prices(tmp_path, client, planned)
        running = read_status(tmp_path)
        assert running['active_wishlist_price_refresh']['job_id'] == 'same-result'
        refresh_due_wishlist_prices(tmp_path, client, running)
    saved = read_status(tmp_path)
    assert attempts == [attempts[0]] * 2 and len(polls) == 2
    assert 'active_wishlist_price_refresh' not in saved
    assert saved['last_wishlist_price_refresh']['status'] == 'complete'
    assert saved['last_wishlist_price_refresh']['price_read'] == 1


def test_wishlist_backoff_delays_only_its_own_slot(tmp_path):
    from grocery.background_maintenance import refresh_due_wishlist_prices

    until = time.time() + 30 * 60
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={'status': 'backoff', 'retry_after': until}))
    state = {'branch_refresh_at': 7, 'last_magnit_scan_at': 8}
    with httpx.Client(base_url='http://testserver', transport=transport) as client:
        refresh_due_wishlist_prices(tmp_path, client, state)
    saved = read_status(tmp_path)
    assert saved['wishlist_price_next_at'] == until
    assert saved['branch_refresh_at'] == 7 and saved['last_magnit_scan_at'] == 8


def test_wishlist_single_source_pause_does_not_delay_other_sources(tmp_path):
    until = time.time() + 24 * 3600
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
        'status': 'backoff', 'retry_after': until, 'paused_sources': ['lenta'],
    }))
    state = {}
    with httpx.Client(base_url='http://testserver', transport=transport) as client:
        background_maintenance.refresh_due_wishlist_prices(tmp_path, client, state)
    checked = state['last_wishlist_price_refresh']['finished_at']
    assert state['wishlist_price_next_at'] == checked + background_maintenance.WISHLIST_PRICE_INTERVAL
    assert state['wishlist_price_next_at'] < until


@pytest.mark.parametrize('publisher', ['magnit', 'lenta'])
def test_maintenance_runs_wishlist_once_when_idle_and_keeps_publisher_pause(tmp_path, monkeypatch, publisher):
    from grocery import publisher_backoff

    now = time.time()
    paused_until = now + 30 * 60
    posts = []
    busy = True

    def handle(request):
        if request.method == 'GET':
            assert request.url.path == '/api/background-status'
            return httpx.Response(200, json={'running_jobs': {'search': int(busy)}})
        assert request.url.path == '/api/wishlist/refresh-due-prices'
        posts.append(request.headers['Idempotency-Key'])
        return httpx.Response(200, json={'status': 'backoff', 'retry_after': paused_until})

    client = httpx.Client
    monkeypatch.setattr(background_maintenance.httpx, 'Client', lambda **kwargs:
                        client(transport=httpx.MockTransport(handle), **kwargs))
    monkeypatch.setattr(background_maintenance,'ensure_server',lambda:None)
    monkeypatch.setattr(background_maintenance,'scheduled_run_due',lambda *_args, **_kwargs:False)
    monkeypatch.setattr(publisher_backoff, 'publisher_retry_after',
                        lambda runtime, source: paused_until if source == publisher else 0)
    background_maintenance.save_status(tmp_path, {'last_magnit_scan_at': now})

    background_maintenance.tick(tmp_path)
    assert not posts
    busy = False
    background_maintenance.tick(tmp_path)
    background_maintenance.tick(tmp_path)
    saved = read_status(tmp_path)
    assert len(posts) == 1
    assert saved['source_paused_until'][publisher] == paused_until
    assert saved['wishlist_price_next_at'] == paused_until
    assert saved['last_wishlist_price_refresh']['status'] == 'backoff'


def test_startup_timeout_preserves_the_saved_task_for_the_next_tick(tmp_path, monkeypatch):
    import pytest
    from grocery import background_maintenance as maintenance

    active = {'job_id': 'saved-job', 'source': 'dixy', 'store_id': 'branch'}
    maintenance.save_status(tmp_path, {'active_job':active})

    def fail_start():
        raise maintenance.CatalogStartupError('catalog_startup_timeout','startup timed out')

    monkeypatch.setattr(maintenance, 'ensure_server', fail_start)
    with pytest.raises(maintenance.CatalogStartupError):
        maintenance.tick(tmp_path)
    saved = maintenance.read_status(tmp_path)
    assert saved['status'] == 'retry_next_tick'
    assert saved['startup_error_code'] == 'catalog_startup_timeout'
    assert saved['active_job'] == active
