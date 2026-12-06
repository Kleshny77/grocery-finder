from datetime import datetime, timezone
from copy import deepcopy
import json
import time

import httpx
import pytest

from grocery.background_maintenance import catalog_tick, home_prices, oldest_branch, poll_fresh_access, read_status, scan_magnit_tick, select_cursor, unpriced_branch
from grocery.deal_watch import Ledger, scheduled_run_due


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


def test_due_wishlist_tick_reuses_attempt_after_lost_start_response(tmp_path):
    from grocery.background_maintenance import refresh_due_wishlist_prices

    calls = []

    def handle(request):
        calls.append((request.method,request.url.path,request.headers.get('Idempotency-Key')))
        if len(calls)==1:
            raise httpx.ReadTimeout('response lost after starting',request=request)
        if request.method=='POST':
            return httpx.Response(200,json={'status':'running','job_id':'saved-due-prices'})
        return httpx.Response(200,json={'status':'complete','check_summary':{
            'selected_at_start':3,'read':2,'unverified':1}})

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ReadTimeout):
            refresh_due_wishlist_prices(tmp_path,client,{})
        before = read_status(tmp_path)
        assert before['active_wishlist_price_refresh']['attempt_key']==calls[0][2]
        refresh_due_wishlist_prices(tmp_path,client,before)

    assert calls[:2]==[('POST','/api/wishlist/refresh-due-prices',calls[0][2])]*2
    assert calls[2:]==[('GET','/api/wishlist/jobs/saved-due-prices',None)]
    state = read_status(tmp_path)
    assert 'active_wishlist_price_refresh' not in state
    assert state['last_wishlist_price_refresh']['job_id']=='saved-due-prices'
    assert state['last_wishlist_price_refresh']['unverified']==1


def cursor(source, key, *, retry_after=0):
    return {'source': source, 'id': key, 'status': 'pending', 'retry_after': retry_after,
            'last_attempt': time.time(), 'state': {'store': {'id': key, 'distance_m': 200}}}


def test_selection_favors_stale_branch_and_skips_blocked_source():
    now = time.time()
    rows = [cursor('perekrestok', '1'), cursor('dixy', '2'), cursor('dixy', '3', retry_after=now+100),
            cursor('dixy', '4')]
    journal = {'dixy:2': {'last_price_example': {'observed_at': datetime.now(timezone.utc).isoformat()}}}
    assert select_cursor(rows, {'perekrestok': now+100}, journal, now=now)['id'] == '4'
    assert select_cursor(rows, {'perekrestok': now+100}, journal, now=now, cursor_cooldowns={'4': now+100})['id'] == '2'


def test_pokra_cursor_cannot_report_a_deal_as_near_home():
    from grocery.zones import location_for

    pokra = {'id': 'center', 'store': {'latitude': 55.7544, 'longitude': 37.6486, 'distance_m': 20}}
    location = location_for()
    home = {'id': 'home', 'store': {'latitude': location.latitude, 'longitude': location.longitude, 'distance_m': 9000}}
    match, = home_prices([pokra, home])
    assert match['id'] == 'home' and match['store']['distance_m'] < 20


def test_stale_branch_probe_uses_home_coordinates_and_skips_recent_attempts():
    from grocery.zones import location_for

    now = datetime(2026, 12, 2, 11, tzinfo=timezone.utc).timestamp()
    location = location_for()
    home = {'latitude':location.latitude,'longitude':location.longitude,'address':'Контрольная улица, 1'}
    stale = {'source': 'magnit', 'store': home, 'last_price_example': {
        'name': 'Молоко 1 л', 'observed_at': '2026-11-25T10:00:00+00:00'}}
    branches = {'old': stale, 'nearer': {**stale, 'last_price_example': {
        **stale['last_price_example'], 'observed_at': '2026-11-27T10:00:00+00:00'}},
        'outside': {**stale, 'store': {**home, 'longitude':location.longitude+0.1}},
        'deferred': {**stale, 'source': 'ermolino'}}
    assert oldest_branch(branches, {}, set(), now=now) == stale
    assert oldest_branch(branches, {'old': now-20}, set(), now=now) == branches['nearer']
    assert oldest_branch(branches, {}, {'magnit'}, now=now) is None


def test_stale_branch_probes_rotate_sources_before_revisiting_one():
    from grocery.zones import location_for

    now = datetime(2026, 12, 5, 19, tzinfo=timezone.utc).timestamp()
    location = location_for()
    store = {'latitude': location.latitude, 'longitude': location.longitude, 'address': 'Контрольная улица, 1'}
    branches = {
        f'{source}:{store_id}': {'source': source, 'store_id': store_id, 'store': store,
                                 'last_price_example': {'name': 'Молоко 1 л', 'observed_at': stamp}}
        for source, store_id, stamp in (
            ('dixy', '127', '2026-11-25T10:00:00+00:00'),
            ('dixy', '350', '2026-11-27T10:00:00+00:00'),
            ('fixprice', '791', '2026-12-02T10:00:00+00:00'),
            ('fixprice', '10306', '2026-12-03T10:00:00+00:00'),
            ('winelab', 'Q587', '2026-12-03T10:00:00+00:00'),
        )
    }
    attempted = {'dixy:1354': now - 60}
    assert oldest_branch(branches, attempted, set(), now=now) == branches['fixprice:791']
    attempted['fixprice:791'] = now
    assert oldest_branch(branches, attempted, set(), now=now) == branches['winelab:Q587']
    assert oldest_branch(branches, attempted, {'winelab'}, now=now) == branches['dixy:127']


@pytest.mark.parametrize('upstream_ok', [True, False])
def test_branch_price_expiry_reuses_lost_start_and_preserves_previous_quote(tmp_path, monkeypatch, upstream_ok):
    import grocery.background_maintenance as maintenance
    import grocery.coverage_journal as coverage_journal
    from grocery.coverage import coverage_inventory
    from grocery.models import Offer, SearchRequest, SourceResult, Store
    from grocery.zones import location_for

    def stamp(seconds):
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()

    expires = time.time()-120
    clock = expires-1
    monkeypatch.setattr(maintenance.time, 'time', lambda: clock)
    home = location_for()
    store = Store(id='996661',name='Магнит',address='Москва, Тестовая улица, 9',
                  latitude=home.latitude,longitude=home.longitude)
    unpriced = {'source': 'dixy', 'store_id': '1660',
                'store': store.model_dump(), 'probe_kind': 'first_address_price'}
    monkeypatch.setattr(maintenance,'unpriced_branch',lambda _coverage, _state, *, now:
                        unpriced if now>=expires else None)
    request = SearchRequest(query='Молоко 900 мл')
    previous = Offer(id='milk',source='magnit',name=request.query,price_rub=79,fulfillment='pickup',
                     sales_channel='magnit_in_store',store=store,store_context_verified=True,
                     observed_at=stamp(expires-900),price_valid_until=stamp(expires))
    current_price_is_valid = coverage_journal.price_is_current
    journal = coverage_journal.CoverageJournal(tmp_path)
    branch_row = store.model_dump() | {'source': 'magnit', 'evidence': 'official_locator', 'distance_m': 0}
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps({
        'stores': [branch_row], 'generated_at': stamp(expires-900), 'inventory_complete': False,
        'latitude':home.latitude, 'longitude':home.longitude, 'radius_m':home.radius_m}))
    with monkeypatch.context() as seed:
        seed.setattr(coverage_journal,'price_is_current',lambda value: current_price_is_valid(
            value,datetime.fromtimestamp(clock,timezone.utc)))
        journal.record(request, SourceResult(source='magnit',status='ok',offers=[previous],stores=[store],
                                             observed_at=previous.observed_at))

    new = previous.model_copy(update={'observed_at':stamp(expires+2),'price_valid_until':None,'price_rub':109})
    seen = []
    new_jobs = {}
    compared = []

    class PriceLedger:
        def compare(self, offers, _wishes, *, check_wishes):
            assert not check_wishes
            compared.extend(row['price_rub'] for row in offers)

    def inventory():
        return coverage_inventory(observations=journal.data,runtime=tmp_path)

    def handle(http_request):
        nonlocal clock
        path = http_request.url.path
        if path=='/api/coverage':
            return httpx.Response(200,json=inventory())
        if path=='/api/search-jobs/start':
            key = http_request.headers['Idempotency-Key']
            seen.append((key,json.loads(http_request.content)))
            if key not in new_jobs:
                clock = expires+3
                status = 'ok' if upstream_ok else 'network_blocked'
                journal.record(request, SourceResult(source='magnit',status=status,stores=[store],
                    observed_at=stamp(clock),offers=[new] if upstream_ok else []))
                new_jobs[key] = {'status':'complete','job_id':'saved','search_id':'lookup',
                                 'sources':[{'source':'magnit','status':status}]}
                raise httpx.ReadTimeout('response lost after starting',request=http_request)
            return httpx.Response(200,json=new_jobs[key])
        if path=='/api/search/lookup/catalog-prices':
            rows = [previous.model_dump()]
            if upstream_ok:
                rows.append(new.model_dump())
            return httpx.Response(200,json={'offers':rows})
        assert path=='/api/wishlist'
        return httpx.Response(200,json={'items':[]})

    ledger = PriceLedger()
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        maintenance.refresh_branch(tmp_path,client,{},ledger)
        assert not seen
        clock = expires+1
        with pytest.raises(httpx.ReadTimeout):
            maintenance.refresh_branch(tmp_path,client,{},ledger)
        restored = read_status(tmp_path)
        maintenance.refresh_branch(tmp_path,client,restored,ledger)
        assert not restored.get('active_branch_refresh')
        coverage = client.get('/api/coverage').json()
        branch = next(row for row in coverage['stores'] if row['id']==store.id)

    assert len(new_jobs)==1 and len(seen)==2 and seen[0]==seen[1]
    assert seen[0][1]['query']==previous.name
    assert seen[0][1]['sources']==['magnit']
    assert restored['last_branch_refresh']['unconfirmed_price_rows']==1
    assert restored['last_branch_refresh']['price_rows']==int(upstream_ok)
    assert compared==([109] if upstream_ok else [])
    price = branch['price_evidence_by_scope']['branch_catalog']
    expected = new if upstream_ok else previous
    assert price['observed_at']==expected.observed_at and price['price_rub']==expected.price_rub
    assert price['validity']==('unknown' if upstream_ok else 'expired')
    assert coverage['mandatory_progress']['with_branch_catalog_price_within_24h']==int(upstream_ok)


def test_stale_winelab_job_targets_saved_pos_without_rewriting_a_legacy_request(tmp_path, monkeypatch):
    import grocery.background_maintenance as maintenance

    branch = {'source':'winelab','store_id':'A001','store':{
        'id':'A001','latitude':55.75,'longitude':37.6,'address':'Москва, Тестовая улица, 9'},
        'last_price_example':{'name':'Вода питьевая'}}
    monkeypatch.setattr(maintenance,'get',lambda *_: {'stores':[],'mandatory_progress':{'closed_exclusions':[]}})
    monkeypatch.setattr(maintenance,'oldest_branch',lambda *_,**__: branch)
    submitted = []

    def busy(_runtime,_client,_state,probe):
        submitted.append((probe['attempt_key'],probe['request'].copy()))
        return {'status':'busy'}

    monkeypatch.setattr(maintenance,'start_or_poll_probe',busy)
    maintenance.refresh_branch(tmp_path,None,{},None)
    request = read_status(tmp_path)['active_branch_refresh']['request']
    assert request['winelab_store_id'] == 'A001' and request['sources'] == ['winelab']
    assert request['max_requests'] == 6
    assert request['location']['address'] == branch['store']['address']

    old_request = {key:value for key,value in request.items() if key != 'winelab_store_id'} | {'max_requests':45}
    legacy = {'attempt_key':'old-winlab-attempt','source':'winelab','store_id':'A001','request':old_request}
    maintenance.refresh_branch(tmp_path,None,{'active_branch_refresh':legacy},None)
    assert len(submitted) == 2 and submitted[-1] == ('old-winlab-attempt',old_request)


def test_unpriced_branch_probe_only_uses_known_eligible_retailer_ids():
    now = time.time()
    exact = {'id':'1660', 'source':'dixy', 'identity_status':'source_record',
             'latitude':55.79, 'longitude':37.78, 'address':'3-я Парковая, 22'}
    x5 = {**exact,'id':'3AFV','source':'pyaterochka'}
    raw = {'stores':[exact, x5, {**exact,'id':'osm:node:1','identity_status':'map_candidate'},
                     {**exact,'id':'1523','has_dated_price_example':True},
                     {**exact,'id':'1520'}, {**exact,'id':'1518','identity_conflict':True},
                     {**exact,'id':'1557'}, {**exact,'id':'edadeal:known','canonical_store_id':'1557',
                                             'has_dated_price_example':True}],
           'mandatory_progress':{'closed_exclusions':[{'source':'dixy','store_id':'1520'}]}}
    assert unpriced_branch(raw, {}, now=now)['store_id'] == '1660'
    retry = {'source_paused_until':{'dixy':now+60}}
    assert unpriced_branch(raw, retry, now=now)['store_id'] == '3AFV'
    retry['branch_refresh_attempts'] = {'pyaterochka:3AFV':now-20}
    assert unpriced_branch(raw, retry, now=now) is None


def test_existing_job_is_recovered_without_another_start(tmp_path):
    from grocery.zones import location_for

    location = location_for()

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
                 'store': {'id':'branch','latitude':location.latitude,'longitude':location.longitude}},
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


def test_excluded_channel_and_deferred_source_are_never_scheduled():
    from grocery.catalog_queue import queue_status, scheduled_at

    channel=cursor('pyaterochka','excluded-channel')
    channel['state']['sales_channel']='yandex_eda'
    deferred=cursor('dobryninsky','deferred-source')
    active=cursor('pyaterochka','direct')
    assert scheduled_at(channel,{}) is None and scheduled_at(deferred,{}) is None
    assert queue_status([channel,deferred,active],{},time.time())['ready']==1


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


@pytest.mark.parametrize(('published_limit','chosen_limit'),[(4,4),(8,8),(10,8)])
@pytest.mark.parametrize('menu_reconfirmed',[True,False])
def test_magnit_tree_background_preserves_job_and_rechecks_partial_before_it_expires(
    tmp_path, monkeypatch, menu_reconfirmed, published_limit, chosen_limit,
):
    import grocery.background_maintenance as maintenance

    clock = time.time()
    monkeypatch.setattr(maintenance.time,'time',lambda:clock)
    branch = {'source':'magnit','id':'501','address':'Филиал 501','latitude':55.8,'longitude':37.7,
              'distance_m':200,'identity_status':'source_record','policy':{'connection_required':True}}
    registry = [dict(branch,id='502',distance_m=40,canonical_store_id='501'),dict(branch,id='503',distance_m=50),
                dict(branch,id='504',distance_m=60,identity_status='map_candidate'),branch]
    observed = []
    polls = []

    def handle(request):
        path = request.url.path
        if path=='/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{'magnit':{
                'endpoint':'/api/promotion-scan-jobs/start','request_field':'snapshot_next_categories','max_batch_categories':published_limit}}})
        if path=='/api/coverage':
            return httpx.Response(200,json={'stores':registry,'mandatory_progress':{'closed_exclusions':[{'source':'magnit','store_id':'503'}]}})
        if request.method=='POST':
            observed.append((request.headers['Idempotency-Key'],json.loads(request.content)))
            if len(observed)==1:
                raise httpx.ReadTimeout('response lost',request=request)
            return httpx.Response(200,json={'status':'running','job_id':'saved-magnit-tree'})
        assert path=='/api/promotion-scan-jobs/saved-magnit-tree'
        polls.append(path)
        if len(polls)==1:
            return httpx.Response(403)
        return httpx.Response(200,json={'status':'partial','store_id':'501','stop_reason':'budget',
            'categories':[{'category_id':7,'state':'read'},{'category_id':8,'state':'partial','next_unread_offset':40}],
            'pending_category_ids':[8,9],'menu_reconfirmed':menu_reconfirmed})

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ReadTimeout):
            maintenance.scan_magnit_tree_tick(tmp_path,client,{})
        with pytest.raises(httpx.HTTPStatusError):
            maintenance.scan_magnit_tree_tick(tmp_path,client,read_status(tmp_path))
        state = read_status(tmp_path)
        assert state['active_magnit_tree']['job_id']=='saved-magnit-tree'
        maintenance.scan_magnit_tree_tick(tmp_path,client,state)
    assert len(observed)==2 and observed[0]==observed[1]
    assert observed[0][1]['store_ids']==['501'] and observed[0][1]['snapshot_next_categories']==chosen_limit
    assert observed[0][1]['max_requests']==36 and observed[0][1]['max_pages']==4
    assert len(polls)==2 and state['last_magnit_tree']['completed_categories']==int(menu_reconfirmed)
    assert state['last_magnit_tree']['pending_categories']==2
    assert state['last_magnit_tree']['continue_before']==clock+2*maintenance.INTERVAL_SECONDS
    assert state['magnit_tree_next_at']==clock+maintenance.INTERVAL_SECONDS
    assert 'active_magnit_tree' not in state and 'last_magnit_scan' not in state


def test_magnit_tree_does_not_discover_or_start_during_durable_retailer_pause(tmp_path):
    from grocery.background_maintenance import scan_magnit_tree_tick
    from grocery.catalog_queue import CatalogQueue

    def no_call(request):
        pytest.fail(f'Retailer pause should prevent API admission: {request.url.path}')

    until=time.time()+1800
    CatalogQueue(tmp_path).pause_source('magnit',until)
    state={}
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(no_call)) as client:
        scan_magnit_tree_tick(tmp_path,client,state)
    assert state['magnit_tree_next_at']==until and 'active_magnit_tree' not in state


@pytest.mark.parametrize('age_filtered',[False,True])
def test_magnit_tree_rotates_after_each_reconfirmed_listing_batch(tmp_path, age_filtered):
    import grocery.background_maintenance as maintenance

    branch = {'source':'magnit','id':'501','address':'Филиал 501','latitude':55.8,'longitude':37.7,
              'distance_m':200,'identity_status':'source_record','policy':{'connection_required':True}}
    stores = [branch, dict(branch,id='502',distance_m=400),dict(branch,id='503',distance_m=450),
              dict(branch,id='504',distance_m=500)]
    started = []

    def handle(request):
        if request.url.path == '/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{'magnit':{
                'endpoint':'/api/promotion-scan-jobs/start','request_field':'snapshot_next_categories',
                'max_batch_categories':8}}})
        if request.url.path == '/api/coverage':
            return httpx.Response(200,json={'stores':stores,'mandatory_progress':{'closed_exclusions':[]}})
        assert request.method=='POST' and request.url.path=='/api/promotion-scan-jobs/start'
        selection = json.loads(request.content)
        store, = selection['store_ids']
        started.append(store)
        row = ({'state':'unresolved','stop_reason':'variants_excluded_by_age_filter'}
               if age_filtered else {'state':'read'})
        return httpx.Response(200,json={'status':'partial' if age_filtered else 'complete',
                                       'job_id':f'batch-{len(started)}','menu_reconfirmed':True,'categories':[row]})

    state = {'branch_paused_until':{'magnit:503':time.time()+900}}
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        for _ in range(4):
            maintenance.scan_magnit_tree_tick(tmp_path,client,state)
            state = read_status(tmp_path)
    assert started == ['501','502','504','501']
    assert state['last_magnit_tree']['continue_before'] == 0
    assert state['last_magnit_tree']['completed_categories'] == int(not age_filtered)
    assert state['last_magnit_tree']['age_filtered_categories'] == int(age_filtered)
    assert not state['magnit_tree_deferred']


def test_magnit_tree_retains_affinity_only_while_partial_snapshot_is_open():
    from datetime import datetime, timezone
    import grocery.background_maintenance as maintenance
    from grocery.magnit_scan import UNVERSIONED_RESUME_SECONDS

    clock = time.time()
    branch = {'source':'magnit','id':'501','address':'Филиал 501','latitude':55.8,'longitude':37.7,
              'distance_m':200,'identity_status':'source_record','policy':{'connection_required':True}}
    registry = {'stores':[branch,dict(branch,id='502',distance_m=400)],
                'mandatory_progress':{'closed_exclusions':[]}}
    opened = clock - UNVERSIONED_RESUME_SECONDS + 30
    partial = [{'first_observed_at':datetime.fromtimestamp(opened,timezone.utc).isoformat()}]
    deadline = maintenance.magnit_tree_continuation_deadline(
        partial,clock=clock,recoverable_order=False,interrupted=False)
    assert deadline == pytest.approx(clock+30)
    state = {'magnit_tree_store':'501','last_magnit_tree':{'continue_before':deadline}}
    assert maintenance.magnit_tree_branch(registry,state,clock=clock)['id']=='501'
    assert maintenance.magnit_tree_branch(registry,state,clock=deadline+1)['id']=='502'
    assert maintenance.magnit_tree_branch(registry,state,clock=deadline+1,for_fields=True)['id']=='501'
    legacy = dict(state,last_magnit_tree={'status':'partial','pending_categories':1,'finished_at':clock})
    assert maintenance.magnit_tree_branch(registry,legacy,clock=clock+maintenance.INTERVAL_SECONDS)['id']=='501'
    assert maintenance.magnit_tree_branch(registry,legacy,clock=clock+2*maintenance.INTERVAL_SECONDS)['id']=='502'
    state['branch_paused_until'] = {'magnit:501':deadline+60}
    assert maintenance.magnit_tree_branch(registry,state,clock=clock)['id']=='502'


def test_magnit_background_prioritizes_an_alternate_order_without_deferring_branch(tmp_path,monkeypatch):
    import grocery.background_maintenance as maintenance

    clock = time.time()
    monkeypatch.setattr(maintenance.time,'time',lambda:clock)
    state = {'active_magnit_tree':{'store_id':'501','job_id':'saved','request':{}}}
    def handle(request):
        assert request.url.path=='/api/promotion-scan-jobs/saved'
        return httpx.Response(200,json={'status':'partial','menu_reconfirmed':True,'pending_category_ids':[8],
            'categories':[{'category_id':8,'state':'unresolved','alternate_sort_pending':'popularity'}]})
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        maintenance.scan_magnit_tree_tick(tmp_path,client,state)
    assert state['magnit_tree_next_at']==clock+maintenance.INTERVAL_SECONDS
    assert state['last_magnit_tree']['continue_before']==clock+2*maintenance.INTERVAL_SECONDS
    assert state['magnit_tree_deferred']=={}
    assert state['magnit_tree_fields_due'] is False


def test_magnit_tree_drains_cards_even_after_branch_listing_is_deferred(tmp_path, monkeypatch):
    import grocery.background_maintenance as maintenance
    import grocery.magnit_field_jobs as field_jobs

    clock = time.time()
    monkeypatch.setattr(maintenance.time,'time',lambda:clock)
    branch = {'source':'magnit','id':'501','address':'Филиал 501','latitude':55.8,'longitude':37.7,
              'distance_m':200,'identity_status':'source_record','policy':{'connection_required':True}}
    target = {'snapshot_id':'a'*32,'snapshot_category_id':8,'snapshot_sort':'price'}
    pending = [{**target},None]
    def choose(runtime, chosen):
        assert runtime==tmp_path and chosen['id']=='501'
        return pending.pop(0)
    monkeypatch.setattr(field_jobs,'next_magnit_field_job',choose)
    posts = []

    def handle(request):
        path = request.url.path
        if path=='/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{'magnit':{
                'endpoint':'/api/promotion-scan-jobs/start','request_field':'snapshot_next_categories',
                'max_batch_categories':8,'field_audit_mode':'snapshot_automatic_details'}}})
        if path=='/api/coverage':
            return httpx.Response(200,json={'stores':[branch,dict(branch,id='502',distance_m=400)],
                                             'mandatory_progress':{'closed_exclusions':[]}})
        assert request.method=='POST' and path=='/api/promotion-scan-jobs/start'
        selection = json.loads(request.content)
        posts.append(selection)
        if selection.get('snapshot_automatic_details'):
            return httpx.Response(200,json={'status':'complete','job_id':'cards','details_attempted':8,
                                            'snapshot':{'field_coverage':{'working_photo':{'confirmed':5,'total':8}}}})
        return httpx.Response(200,json={'status':'complete','job_id':'listing','menu_reconfirmed':True,
                                        'categories':[{'state':'read'}],'pending_category_ids':[]})

    state={'magnit_tree_store':'501','magnit_tree_fields_due':True,'magnit_tree_deferred':{'501':clock+3600},
           'last_magnit_tree':{'job_id':'previous'},'last_magnit_scan':{'job_id':'promotions'}}
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        maintenance.scan_magnit_tree_tick(tmp_path,client,state)
        assert state['last_magnit_tree']['job_id']=='previous'
        assert state['last_magnit_fields']['attempted_cards']==8
        assert state['magnit_tree_fields_due'] and state['magnit_tree_next_at']==clock+maintenance.INTERVAL_SECONDS
        maintenance.scan_magnit_tree_tick(tmp_path,client,state)
    assert posts[0]['snapshot_verify_photos'] and posts[0]['snapshot_id']==target['snapshot_id']
    assert posts[0]['store_ids']==['501'] and posts[1]['store_ids']==['502']
    assert state['last_magnit_tree']['job_id']=='listing' and state['last_magnit_scan']['job_id']=='promotions'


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


def x5_field_cursor(key='fields', generation='a'*32):
    row = {**cursor('pyaterochka',key),'status':'complete','x5_detail_generation':generation}
    row['state'].update(source='pyaterochka',query=key,sales_channel='direct',store={'id':'37PB'})
    return row


def x5_field_summary(row, **changes):
    return {'queue_id':row['id'],'generation':row['x5_detail_generation'],
            'field_ready':5,'field_pending':5,**changes}


def install_x5_field_queue(monkeypatch, rows, summaries):
    from grocery.catalog_queue import CatalogQueue
    monkeypatch.setattr(CatalogQueue,'rows',lambda self:rows)
    monkeypatch.setattr(CatalogQueue,'x5_detail_progress',lambda self,selected:summaries)


@pytest.mark.parametrize('blocked', ['source','cursor','branch','row','field','policy','channel',
                                   'generation','not_ready','unsupported'])
def test_x5_field_selector_obeys_policy_scope_generation_and_all_pauses(monkeypatch, blocked):
    from grocery import background_maintenance as maintenance

    now = time.time()
    row = x5_field_cursor()
    summary = x5_field_summary(row)
    state = {}
    key = maintenance.field_work_key(row['id'],row['last_attempt'],summary['generation'])
    if blocked == 'source': state['source_paused_until'] = {'pyaterochka':now+100}
    elif blocked == 'cursor': state['cursor_paused_until'] = {row['id']:now+100}
    elif blocked == 'branch': state['branch_paused_until'] = {'pyaterochka:37PB':now+100}
    elif blocked == 'row': row['retry_after'] = now+100
    elif blocked == 'field': state['field_attempts'] = {key:{'retry_after':now+100}}
    elif blocked == 'policy':
        original = maintenance.source_policy
        monkeypatch.setattr(maintenance,'source_policy',lambda source:original(source) | {'scheduled_discovery':source!='pyaterochka'})
    elif blocked == 'channel': row['state']['sales_channel'] = 'edadeal'
    elif blocked == 'generation': summary['generation'] = 'another-generation'
    elif blocked == 'not_ready': summary['field_ready'] = 0
    elif blocked == 'unsupported': state['x5_fields_unsupported_until'] = now+100
    selected, pending = maintenance.select_field_audit(None,[row],state,now=now,x5_progress=[summary])
    assert selected is None
    if blocked in {'source','cursor','branch','row','field','not_ready'}:
        assert pending


def test_x5_field_selector_rotates_queries_and_does_not_carry_old_generation_pause():
    from grocery import background_maintenance as maintenance

    now = time.time()
    first, second = x5_field_cursor('curd'), x5_field_cursor('milk')
    old_key = maintenance.field_work_key(first['id'],first['last_attempt'],'a'*32)
    state = {'field_attempts':{old_key:{'attempted_at':now,'retry_after':now+100}}}
    chosen, pending = maintenance.select_field_audit(None,[first,second],state,now=now,
        x5_progress=[x5_field_summary(first),x5_field_summary(second)])
    assert pending and chosen['id']=='milk'
    first['x5_detail_generation'] = 'b'*32
    chosen, pending = maintenance.select_field_audit(None,[first],state,now=now,
                                                     x5_progress=[x5_field_summary(first)])
    assert pending and chosen['x5_field_generation']=='b'*32


def test_x5_field_slot_leaves_regular_catalog_turns_available(tmp_path, monkeypatch):
    from grocery import background_maintenance as maintenance

    fields, pages = x5_field_cursor(), cursor('dixy','pages')
    install_x5_field_queue(monkeypatch,[fields,pages],[x5_field_summary(fields)])
    first = maintenance.prepare_catalog_attempt(tmp_path,{'batches_started':0})
    slot = maintenance.prepare_catalog_attempt(tmp_path,{'batches_started':1})
    third = maintenance.prepare_catalog_attempt(tmp_path,{'batches_started':2})
    assert first['request']['queue_id']==third['request']['queue_id']=='pages'
    request = slot['request']
    assert request['queue_id']=='fields' and request['x5_field_generation']=='a'*32
    assert request['x5_field_limit']==3 and request['max_requests']==11
    assert request['idle_only'] is True and request['retry_prices'] is False
    assert request['expected_last_attempt']==fields['last_attempt']


def test_x5_field_job_recovers_exact_start_and_does_not_publish_price_events(tmp_path, monkeypatch):
    from grocery import background_maintenance as maintenance

    row = x5_field_cursor()
    install_x5_field_queue(monkeypatch,[row],[x5_field_summary(row)])
    original = deepcopy(row)
    posts, reads = [], []
    result = {'status':'field_audit_pending','field_audit':{'checked':3,'pending':2},
              'field_coverage':{'nutrition':{'confirmed':3,'total':5}},
              'confirmed':3,'search_id':'must-not-republish','continuation':{'pages_read':10}}

    class NoEvents:
        def compare(self,*args,**kwargs):
            pytest.fail('A field read published price or stock notifications')

    def handle(request):
        reads.append((request.method,request.url.path))
        if request.url.path=='/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{'pyaterochka':{'field_audit_limit':'x5_field_limit'}}})
        if request.method=='POST':
            posts.append((request.headers['Idempotency-Key'],json.loads(request.content)))
            if len(posts)==1:
                raise httpx.ReadTimeout('Job started, response lost',request=request)
            return httpx.Response(200,json={'status':'running','job_id':'x5-fields'})
        assert request.url.path==maintenance.JOBS+'x5-fields'
        return httpx.Response(200,json=result)

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ReadTimeout):
            catalog_tick(tmp_path,client,{},NoEvents())
        state = read_status(tmp_path)
        assert state['pending_start']['request']==posts[0][1]
        assert posts[0][1]['x5_field_limit']==3 and posts[0][1]['max_requests']==11
        catalog_tick(tmp_path,client,state,NoEvents())
    assert posts[0]==posts[1] and reads.count(('GET','/api/shopping-capabilities'))==1
    assert reads.count(('GET',maintenance.JOBS+'x5-fields'))==1
    batch = read_status(tmp_path)['last_batch']
    assert batch['journal_status']=='field_audit' and batch['field_audit']==result['field_audit']
    assert batch['field_coverage']==result['field_coverage'] and batch['x5_field_generation']=='a'*32
    assert batch['pages_read']==batch['price_rows']==0 and batch['new_deal_event_ids']==[]
    assert row==original and 'active_job' not in state and 'pending_start' not in state


@pytest.mark.parametrize('capability', [None,{}, {'field_audit_limit':'old-field'}])
def test_old_server_skips_x5_field_mode_but_starts_one_regular_job(tmp_path, monkeypatch, capability):
    from grocery import background_maintenance as maintenance

    field, pages = x5_field_cursor(), cursor('dixy','pages')
    install_x5_field_queue(monkeypatch,[field,pages],[x5_field_summary(field)])
    calls = []

    def handle(request):
        calls.append((request.method,request.url.path))
        if request.url.path=='/api/shopping-capabilities':
            return httpx.Response(404) if capability is None else httpx.Response(200,
                json={'catalog_category_queue':{'pyaterochka':capability}})
        if request.method=='POST':
            body = json.loads(request.content)
            assert body['queue_id']=='pages' and 'x5_field_limit' not in body
            return httpx.Response(200,json={'status':'running','job_id':'ordinary'})
        assert request.url.path==maintenance.JOBS+'ordinary'
        return httpx.Response(200,json={'status':'complete'})

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        state = {'batches_started':1}
        catalog_tick(tmp_path,client,state,None)
    assert state['x5_fields_unsupported_until']>time.time()
    assert calls.count(('POST','/api/catalog-queue/continue'))==1
    assert state['last_batch']['queue_id']=='pages'


def test_one_x5_field_start_per_tick_and_resumed_active_job_only_polls(tmp_path, monkeypatch):
    from grocery import background_maintenance as maintenance

    rows = [x5_field_cursor('curd'),x5_field_cursor('milk')]
    install_x5_field_queue(monkeypatch,rows,[x5_field_summary(row) for row in rows])
    calls = []

    def handle(request):
        calls.append((request.method,request.url.path))
        if request.url.path=='/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{'pyaterochka':{'field_audit_limit':'x5_field_limit'}}})
        if request.method=='POST':
            return httpx.Response(200,json={'status':'running','job_id':'one'})
        assert request.url.path==maintenance.JOBS+'one'
        return httpx.Response(200,json={'status':'field_audit_pending','field_audit':{'pending':3}})

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        state = {}
        catalog_tick(tmp_path,client,state,None)
        assert calls.count(('POST','/api/catalog-queue/continue'))==1
        active = {key:state['last_batch'][key] for key in ('job_id','queue_id','source','store_id',
                  'x5_field_limit','x5_field_generation','field_work_key','started_at')}
        calls.clear()
        catalog_tick(tmp_path,client,{'active_job':active},None)
    assert calls==[('GET',maintenance.JOBS+'one')]


def test_x5_field_refusal_retains_publisher_backoff_without_price_events(tmp_path):
    from grocery import background_maintenance as maintenance

    deadline = time.time()+7200
    active = {'job_id':'blocked','source':'pyaterochka','store_id':'37PB','queue_id':'fields',
              'x5_field_limit':3,'x5_field_generation':'a'*32,'field_work_key':'fields:gen'}
    state = {'active_job':active}
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(
        lambda request:httpx.Response(200,json={'status':'rate_limited','retry_after':deadline,
                                               'field_audit':{'pending':5}}))) as client:
        catalog_tick(tmp_path,client,state,None)
    assert state['source_paused_until']['pyaterochka']>=deadline
    assert state['last_batch']['journal_status']=='field_audit'
    assert state['last_batch']['new_deal_event_ids']==[] and state['last_batch']['price_rows']==0


def perekrestok_label_cursor(generation='a'*64):
    row = {**cursor('perekrestok','labels'),'status':'complete'}
    row['state'].update(source='perekrestok',sales_channel='direct',store={'id':'998'},
                        scope='selected_store_category_feed',perekrestok_category={
                            'category_id':117,'selected_sap_id':'2017','generation':generation})
    return row


@pytest.mark.parametrize(('pause_kind','waiting'), [
    ('none',True), ('plan',True), ('field',True), ('row',True), ('branch',True),
    ('source',True), ('cursor',True), ('stale_plan',False), ('no_pending',False),
    ('unfinished',False), ('menu_candidate',False), ('superseded',False), ('wrong_channel',False),
])
def test_perekrestok_label_selector_obeys_generation_scope_and_cooldowns(tmp_path, monkeypatch, pause_kind, waiting):
    from grocery import background_maintenance as maintenance, perekrestok_field_audit

    now = time.time()
    row = perekrestok_label_cursor()
    plan = {'generation':'a'*64,'pending':5,'retry_after':0}
    state = {}
    key = maintenance.field_work_key(row['id'],row['last_attempt'],plan['generation'])
    if pause_kind == 'plan': plan['retry_after'] = now+100
    elif pause_kind == 'field': state['field_attempts'] = {key:{'retry_after':now+100}}
    elif pause_kind == 'row': row['retry_after'] = now+100
    elif pause_kind == 'branch': state['branch_paused_until'] = {'perekrestok:998':now+100}
    elif pause_kind == 'source': state['source_paused_until'] = {'perekrestok':now+100}
    elif pause_kind == 'cursor': state['cursor_paused_until'] = {row['id']:now+100}
    elif pause_kind == 'stale_plan': plan['generation'] = 'b'*64
    elif pause_kind == 'no_pending': plan['pending'] = 0
    elif pause_kind == 'unfinished': row['status'] = 'pending'
    elif pause_kind == 'menu_candidate': row['state']['scope'] = 'perekrestok_menu_candidate'
    elif pause_kind == 'superseded': row['state']['perekrestok_anchor_superseded'] = True
    elif pause_kind == 'wrong_channel': row['state']['sales_channel'] = 'edadeal'

    calls = []

    def field_plan(runtime, candidate, *, now):
        calls.append((runtime,candidate,now))
        return plan

    monkeypatch.setattr(perekrestok_field_audit,'field_plan',field_plan)
    selected, pending = maintenance.select_field_audit(maintenance.CatalogProgress(tmp_path),[row],state,now=now)
    assert selected == (row if pause_kind == 'none' else None)
    assert pending is waiting
    if pause_kind in {'unfinished','menu_candidate','superseded','wrong_channel'}:
        assert not calls
    else:
        assert calls == [(tmp_path,row,now)]


@pytest.mark.parametrize('first_delay', [0,100])
def test_perekrestok_label_selector_considers_each_category_in_one_store(tmp_path, monkeypatch, first_delay):
    from grocery import background_maintenance as maintenance, perekrestok_field_audit

    now = time.time()
    first = perekrestok_label_cursor()
    second = perekrestok_label_cursor('b'*64)
    second.update(id='another-category',last_attempt=first['last_attempt']-1)
    second['state']['perekrestok_category']['category_id'] = 118
    visited = []

    def field_plan(runtime, row, *, now):
        category = row['state']['perekrestok_category']
        visited.append(category['category_id'])
        if category['category_id'] == 117:
            return {'generation':'a'*64,'pending':int(bool(first_delay)),
                    'retry_after':now+first_delay if first_delay else 0}
        return {'generation':'b'*64,'pending':5,'retry_after':0}

    monkeypatch.setattr(perekrestok_field_audit,'field_plan',field_plan)
    selected, pending = maintenance.select_field_audit(maintenance.CatalogProgress(tmp_path),
                                                       [first,second],{},now=now)
    assert selected == second and pending
    assert visited == [117,118]


@pytest.mark.parametrize('superseded', [False,True])
def test_perekrestok_label_selector_does_not_read_conflicting_sap_for_same_section(tmp_path, monkeypatch, superseded):
    from grocery import background_maintenance as maintenance, perekrestok_field_audit

    current = perekrestok_label_cursor()
    competing = perekrestok_label_cursor('b'*64)
    competing.update(id='another-sap',last_attempt=current['last_attempt']+1)
    competing['state']['perekrestok_category']['selected_sap_id'] = '3291'
    competing['state']['perekrestok_anchor_superseded'] = superseded
    visited = []

    def field_plan(runtime, row, *, now):
        visited.append(row['id'])
        return {'generation':'a'*64,'pending':5,'retry_after':0}

    monkeypatch.setattr(perekrestok_field_audit,'field_plan',field_plan)
    selected, pending = maintenance.select_field_audit(maintenance.CatalogProgress(tmp_path),
                                                       [current,competing],{},now=time.time())
    assert (selected,pending) == ((current,True) if superseded else (None,False))
    assert visited == ([current['id']] if superseded else [])


def test_perekrestok_label_job_replays_same_start_and_records_fields_only(tmp_path, monkeypatch):
    from grocery import background_maintenance as maintenance, perekrestok_field_audit

    labels, pages = perekrestok_label_cursor(), cursor('dixy','pages')
    monkeypatch.setattr(maintenance.CatalogQueue,'rows',lambda self:[labels,pages])
    monkeypatch.setattr(perekrestok_field_audit,'field_plan',lambda *args,**kwargs:{
        'generation':'a'*64,'pending':5,'retry_after':0})
    posts, reads = [], []
    result = {'status':'labels_audited','field_audit':{'checked':4,'pending':1},
              'field_coverage':{'nutrition':{'confirmed':20,'total':99}},
              'confirmed':4,'search_id':'must-not-republish','continuation':{'pages_read':10}}

    def handle(request):
        reads.append((request.method,request.url.path))
        if request.url.path == '/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{
                'perekrestok':{'field_audit_limit':'perekrestok_label_limit'}}})
        if request.method == 'POST':
            posts.append((request.headers['Idempotency-Key'],json.loads(request.content)))
            if len(posts) == 1:
                raise httpx.ReadTimeout('Job started, response lost',request=request)
            return httpx.Response(200,json={'status':'running','job_id':'labels'})
        assert request.url.path == maintenance.JOBS+'labels'
        return httpx.Response(200,json=result)

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        assert maintenance.prepare_catalog_attempt(tmp_path,{})['request']['queue_id'] == 'pages'
        with pytest.raises(httpx.ReadTimeout):
            catalog_tick(tmp_path,client,{'batches_started':1},None)
        state = read_status(tmp_path)
        assert state['pending_start']['request'] == posts[0][1]
        assert posts[0][1] == {'queue_id':'labels','budget_seconds':60,'idle_only':True,'retry_prices':False,
                              'expected_last_attempt':labels['last_attempt'],'perekrestok_label_limit':4,
                              'perekrestok_label_generation':'a'*64,'max_requests':8}
        catalog_tick(tmp_path,client,state,None)

    assert posts[0] == posts[1] and reads.count(('GET','/api/shopping-capabilities')) == 1
    assert reads.count(('GET',maintenance.JOBS+'labels')) == 1
    batch = read_status(tmp_path)['last_batch']
    assert batch['reason'] == 'labels_audited' and batch['journal_status'] == 'field_audit'
    assert batch['field_audit'] == result['field_audit'] and batch['field_coverage'] == result['field_coverage']
    assert batch['perekrestok_label_generation'] == 'a'*64
    assert batch['pages_read'] == batch['price_rows'] == 0 and not batch['new_deal_event_ids']


def test_old_server_skips_perekrestok_label_mode_for_the_regular_turn(tmp_path, monkeypatch):
    from grocery import background_maintenance as maintenance, perekrestok_field_audit

    labels, pages = perekrestok_label_cursor(), cursor('dixy','pages')
    monkeypatch.setattr(maintenance.CatalogQueue,'rows',lambda self:[labels,pages])
    monkeypatch.setattr(perekrestok_field_audit,'field_plan',lambda *args,**kwargs:{
        'generation':'a'*64,'pending':5,'retry_after':0})
    posts = []

    def handle(request):
        if request.url.path == '/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{
                'perekrestok':{'request_field':'perekrestok_category'}}})
        if request.method == 'POST':
            posts.append(json.loads(request.content))
            return httpx.Response(200,json={'status':'running','job_id':'ordinary'})
        assert request.url.path == maintenance.JOBS+'ordinary'
        return httpx.Response(200,json={'status':'complete'})

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        state = {'batches_started':1}
        catalog_tick(tmp_path,client,state,None)

    request, = posts
    assert request['queue_id'] == 'pages' and 'perekrestok_label_limit' not in request
    assert state['perekrestok_fields_unsupported_until'] > time.time()


def test_perekrestok_label_branch_refusal_preserves_deadline_and_records_fields(tmp_path):
    from grocery import background_maintenance as maintenance

    deadline = time.time()+7200
    active = {'job_id':'blocked','source':'perekrestok','store_id':'998','queue_id':'labels',
              'perekrestok_label_limit':4,'perekrestok_label_generation':'a'*64,'field_work_key':'labels:gen'}
    state = {'active_job':active}
    result = {'status':'http_forbidden','failure_scope':'branch','retry_after':deadline,'field_audit':{'pending':5}}

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(
        lambda request:httpx.Response(200,json=result))) as client:
        catalog_tick(tmp_path,client,state,None)

    assert state['branch_paused_until']['perekrestok:998'] == deadline
    assert state['cursor_paused_until']['labels'] == deadline
    assert 'perekrestok' not in state.get('source_paused_until',{})
    assert state['last_batch']['journal_status'] == 'field_audit'
    assert state['last_batch']['field_audit'] == result['field_audit']
    assert not state['last_batch']['new_deal_event_ids'] and state['last_batch']['price_rows'] == 0


@pytest.mark.parametrize('reason, branch_blocked', [
    ('context_unverified',True), ('lenta_menu_unverified',True), ('lenta_category_window_unverified',False),
])
def test_lenta_background_branch_pause_only_applies_to_branch_context(tmp_path, reason, branch_blocked):
    deadline = time.time()
    state = {'active_job':{'source':'lenta','store_id':'382','queue_id':'section','job_id':'saved'}}

    def handle(request):
        assert request.url.path=='/api/catalog-queue/jobs/saved'
        return httpx.Response(200,json={'status':reason,'pages_read':0})

    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        catalog_tick(tmp_path,client,state,None)

    assert state['last_batch']['reason']==reason and state['last_batch']['pages_read']==0
    assert not state.get('source_paused_until')
    pause = state.get('branch_paused_until',{}).get('lenta:382',0)
    assert (pause>deadline)==branch_blocked
    assert state['last_batch']['failure_scope']==('branch' if branch_blocked else None)


def test_winelab_photo_slot_never_pauses_or_reschedules_prices(tmp_path,monkeypatch):
    from grocery import background_maintenance as maintenance, winelab_photo_audit

    photo = cursor('winelab','photos')
    photo['state'].update(source='winelab',scope='search_results',query='вода',sales_channel='direct')
    pages = cursor('dixy','pages')
    monkeypatch.setattr(maintenance.CatalogQueue,'rows',lambda self:[photo,pages])
    monkeypatch.setattr(winelab_photo_audit,'photo_plan',lambda *args,**kwargs:{'pending':6,'ready':6,'retry_after':0})
    deadline = time.time()+3600
    requests = []

    def handle(request):
        if request.url.path=='/api/shopping-capabilities':
            return httpx.Response(200,json={'catalog_category_queue':{'winelab':{'field_audit_limit':'winelab_photo_limit'}}})
        if request.method=='POST':
            requests.append(json.loads(request.content))
            return httpx.Response(200,json={'status':'running','job_id':'winelab-photo-job'})
        assert request.url.path==maintenance.JOBS+'winelab-photo-job'
        return httpx.Response(200,json={'status':'backoff','failure_scope':'photo','retry_after':deadline})

    price_attempt = time.time()-900
    state = {'batches_started':1,'source_last_attempts':{'winelab':price_attempt}}
    with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(handle)) as client:
        catalog_tick(tmp_path,client,state,None)

    request, = requests
    assert request['queue_id']=='photos' and request['winelab_photo_limit']==request['max_requests']==4
    assert state['winelab_photos_paused_until']==deadline
    assert state['source_last_attempts']['winelab']==price_attempt and not state['source_paused_until']
    assert not state['cursor_paused_until']
    assert state['last_batch']['journal_status']=='field_audit' and not state['last_batch']['price_rows']
