from datetime import datetime, timedelta, timezone

import httpx
import pytest

from grocery.deal_watch import Ledger, plan, promotion_plan, advance_promotion, run, wait_job
from grocery.models import DealsRequest, Offer, Store, now


def offer(pid='new', **changes):
    row = Offer(id=pid, source='magnit', name='Шоколад 100г', price_rub=50,
                regular_price_rub=100, amount=100, amount_unit='g',
                store=Store(id='shop', name='Магнит', address='Москва', distance_m=500,latitude=55.8,longitude=37.7),
                store_context_verified=True, fulfillment='pickup').model_dump()
    return {**row, **changes}


def test_new_50_percent_deal_alerts_once_even_in_other_branch(tmp_path):
    ledger = Ledger(tmp_path)
    first = ledger.compare([offer()], {'items': []})
    assert first['event_count'] == 1 and first['new_deals'][0]['discount_percent'] == 50
    another = offer(store={**offer()['store'], 'id': 'other'})
    assert Ledger(tmp_path).compare([another], {'items': []})['event_count'] == 0


def test_saved_excluded_channel_prices_do_not_trigger_wishlist_or_deal_alerts(tmp_path):
    from grocery.deal_watch import wish_state

    old=offer(source='pyaterochka',sales_channel='yandex_eda')
    direct={**old,'sales_channel':'direct'}
    assert Ledger(tmp_path).compare([old],{'items':[]})['event_count']==0
    row={'original':direct,'current':old,'check_status':'refreshed'}
    assert wish_state(row) is None
    assert wish_state({**row,'current':direct})=='available'


def test_conditional_alerts_keep_the_single_price_and_minimum(tmp_path):
    row=offer(price_rub=100,regular_price_rub=None,quantity_promotion={
        'price_rub':49.99,'minimum_quantity':4,'condition':'от 4 шт','requires_loyalty':True})
    ledger=Ledger(tmp_path)
    event=ledger.compare([row],{'items':[]})['new_deals'][0]
    assert event['price_rub']==100 and event['discount_percent']==50
    assert event['quantity_promotion']['minimum_quantity']==4
    assert ledger.compare([row],{'items':[]})['new_deals']==[]


def test_conditional_alerts_respect_numeric_stock_without_losing_single_price(tmp_path):
    promotion = {'price_rub':39.99,'minimum_quantity':4,'requires_loyalty':True,'condition':'от 4 шт'}
    ledger = Ledger(tmp_path)
    insufficient = offer('below', name='Шоколад яблоко 100г', price_rub=70, stock=3, quantity_promotion=promotion)
    ordinary = offer('single', name='Шоколад груша 100г', stock=2, quantity_promotion=promotion)
    enough = offer('set', name='Шоколад манго 100г', price_rub=70, stock=4, quantity_promotion=promotion)
    events = ledger.compare([insufficient, ordinary, enough], {'items': []})['new_deals']
    assert {row['id'] for row in events} == {'single', 'set'}
    assert next(row for row in events if row['id'] == 'single')['quantity_promotion'] is None
    assert ordinary['quantity_promotion'] == promotion


def test_expired_bundle_still_shows_its_original_discount_in_the_change_event(tmp_path):
    clock = datetime.now(timezone.utc)
    original = offer(price_rub=100, regular_price_rub=None, observed_at=(clock-timedelta(hours=2)).isoformat(),
                     quantity_promotion={'price_rub':50,'minimum_quantity':2,'condition':'1 + 1 по карте',
                                         'requires_loyalty':True,'bundle_total_rub':100,
                                         'valid_until':(clock-timedelta(hours=1)).isoformat()})
    current = offer(price_rub=100, regular_price_rub=None, observed_at=clock.isoformat())
    row = {'key':'chosen','disposition':'wishlist','original':original,'current':current,
           'check_status':'refreshed','checked_at':clock.isoformat()}
    ledger = Ledger(tmp_path)
    event, = ledger.compare([], {'items':[row]}, as_of=clock)['wishlist_events']
    assert event['kind'] == 'discount_not_listed'
    assert event['previous_discount_percent'] == 50 and event['discount_percent'] is None
    assert not ledger.compare([], {'items':[row]}, as_of=clock)['wishlist_events']


def test_daily_check_distinguishes_waiting_missed_partial_and_complete():
    from grocery.deal_watch import daily_check
    assert daily_check(None,datetime(2026,12,2,6,59,tzinfo=timezone.utc))['state']=='waiting'
    clock=datetime(2026,12,2,7,10,tzinfo=timezone.utc)
    assert daily_check(None,clock)['state']=='missed'
    run={'started_at':'2026-12-02T07:00:00+00:00','status':'partial'}
    assert daily_check(run,clock)['state']=='partial'
    assert daily_check({**run,'status':'complete'},clock)['state']=='complete'


def test_known_reviewed_stale_conditional_or_outside_prices_do_not_alert(tmp_path):
    ledger = Ledger(tmp_path)
    ledger.seed([offer('known')], [])
    stale = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    rows = [offer('known'), offer('archived'), offer('under', price_rub=50.01),
            offer('stale', observed_at=stale), offer('cached', cache_hit=True),
            offer('bulk', applied_min_quantity=2), offer('unknown', store_context_verified=False),
            offer('far', store={**offer()['store'], 'distance_m': 3100}),
            offer('no_stock', stock=0)]
    reviewed = {'items': [{'original': offer('archived'), 'disposition': 'archive'}]}
    assert ledger.compare(rows, reviewed)['event_count'] == 0


def test_cheaper_ordinary_price_wins_over_advertised_discount(tmp_path):
    ledger = Ledger(tmp_path)
    rows = [offer(price_rub=40, regular_price_rub=None), offer(price_rub=50, regular_price_rub=200)]
    assert ledger.compare(rows, {'items': []})['event_count'] == 0


def test_disappearance_requires_fresh_evidence_and_notifies_only_on_transition(tmp_path):
    ledger = Ledger(tmp_path)
    row = {'key': 'chosen', 'disposition': 'wishlist', 'original': offer(),
           'current': offer(availability='unavailable', stock=0), 'check_status': 'error', 'checked_at': now()}
    assert ledger.compare([], {'items': [row]})['event_count'] == 0
    row['check_status'] = 'unavailable'
    assert ledger.compare([], {'items': [row]})['wishlist_events'][0]['kind'] == 'unavailable'
    row['check_status'] = 'unconfirmed'
    assert ledger.compare([], {'items': [row]})['event_count'] == 0
    row['check_status'] = 'unavailable'
    assert Ledger(tmp_path).compare([], {'items': [row]})['event_count'] == 0
    row.update(current=offer(), check_status='refreshed')
    assert ledger.compare([], {'items': [row]})['wishlist_events'][0]['kind'] == 'available_again'
    row.update(current=offer(regular_price_rub=None), check_status='refreshed')
    assert ledger.compare([], {'items': [row]})['wishlist_events'][0]['kind'] == 'discount_not_listed'


def test_price_changes_use_last_observation_and_do_not_repeat(tmp_path):
    ledger=Ledger(tmp_path)
    row={'key':'chosen','disposition':'wishlist','original':offer(),
         'current':offer(price_rub=60),'check_status':'refreshed','checked_at':now()}
    event=ledger.compare([],{'items':[row]})['wishlist_events'][0]
    assert event['kind']=='price_changed' and event['price_change_rub']==10
    assert Ledger(tmp_path).compare([],{'items':[row]})['event_count']==0
    row['current']=offer(price_rub=45)
    event=Ledger(tmp_path).compare([],{'items':[row]})['wishlist_events'][0]
    assert event['price_change_rub']==-15 and event['previous']['price_rub']==60


def test_discount_change_restore_and_conditions(tmp_path):
    ledger=Ledger(tmp_path)
    row={'key':'chosen','disposition':'wishlist','original':offer(),
         'current':offer(regular_price_rub=125),'check_status':'refreshed','checked_at':now()}
    event=ledger.compare([],{'items':[row]})['wishlist_events'][0]
    assert event['kind']=='discount_changed' and event['discount_percent']==60
    row['current']=offer(regular_price_rub=None)
    assert ledger.compare([],{'items':[row]})['wishlist_events'][0]['kind']=='discount_not_listed'
    row['current']=offer()
    assert ledger.compare([],{'items':[row]})['wishlist_events'][0]['kind']=='discount_restored'
    row['current']=offer(requires_loyalty=True)
    assert ledger.compare([],{'items':[row]})['wishlist_events'][0]['kind']=='conditions_changed'


def test_other_branch_and_stale_price_do_not_change_baseline(tmp_path):
    ledger=Ledger(tmp_path)
    row={'key':'chosen','disposition':'wishlist','original':offer(),
         'current':offer(price_rub=90,store={**offer()['store'],'id':'other'}),'check_status':'refreshed','checked_at':now()}
    assert ledger.compare([],{'items':[row]})['event_count']==0
    row['current']=offer(price_rub=90,observed_at=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat())
    assert ledger.compare([],{'items':[row]})['event_count']==0
    row['current']=offer(price_rub=55)
    assert ledger.compare([],{'items':[row]})['wishlist_events'][0]['price_change_rub']==5


def test_plans_obey_existing_budgets_and_rotate_additional_networks():
    sources = set()
    for i in range(13):
        batches = plan(i)
        assert sum(b['budget_seconds'] for b in batches) == 150
        for b in batches:
            request = DealsRequest.model_validate(b)
            assert request.refresh and request.verified_only and request.location.radius_m == 3000
        sources.update(batches[1]['sources'])
    assert len(sources) == 13 and {'azbuka', 'auchan', 'vkusvill'} <= sources
    assert 'dobryninsky' not in sources
    assert not {'avoska','coolclever','lavka','metro'} & sources


def test_promotion_scan_resumes_pages_and_unvisited_stores(tmp_path):
    ledger = Ledger(tmp_path)
    request = promotion_plan(ledger, 0)[0]
    advance_promotion(ledger, request, {'next_store_offset': 4, 'branches': [
        {'store_id': 'branch', 'scan': {'next_offset': 1600, 'stop_reason': None}}]})
    tail = promotion_plan(ledger, 0)[0]
    assert tail['store_ids'] == ['branch'] and tail['page_offset'] == 1600
    advance_promotion(ledger, tail, {'branches': [{'store_id': 'branch', 'scan': {'next_offset': None}}]})
    assert promotion_plan(ledger, 0)[0]['store_offset'] == 4
    assert sum(r['budget_seconds'] for r in plan(0) + promotion_plan(ledger, 0)) == 300


def test_magnit_breadth_runs_after_continuation_even_at_start_of_rotation(tmp_path):
    from grocery.deal_watch import promotion_request

    ledger = Ledger(tmp_path)
    ledger.scan_position('magnit', {'store_offset':0,'pages':[{'id':'one','offset':120}],
                                    'last_was_breadth':False})
    breadth = promotion_request(ledger,'magnit')
    assert breadth['store_offset'] == 0 and not breadth.get('store_ids')
    advance_promotion(ledger,breadth,{'next_store_offset':1,'branches':[]})
    tail = promotion_request(ledger,'magnit')
    assert tail['store_ids'] == ['one'] and tail['page_offset'] == 120
    advance_promotion(ledger,tail,{'branches':[{'store_id':'one','state':'unavailable',
                                               'scan':{'next_offset':120,'stop_reason':'repeated_page'}}]})
    breadth = promotion_request(ledger,'magnit')
    assert breadth['store_offset'] == 1 and breadth['skip_store_ids'] == ['one']


def test_discovery_does_not_overwrite_wishlist_coverage(tmp_path):
    ledger = Ledger(tmp_path)
    row = {'key': 'chosen', 'disposition': 'wishlist', 'original': offer(), 'current': offer(),
           'check_status': 'unconfirmed', 'checked_at': now()}
    ledger.compare([], {'items': [row]})
    ledger.compare([offer('found')], {'items': [row]}, check_wishes=False)
    summary = ledger.pending()['wishlist_summary']
    assert summary['total'] == len(summary['unverified']) == 1
    assert summary['discounted'] == summary['without_discount'] == summary['unavailable'] == 0
    assert summary['changes_this_check'] == 0


def test_unread_store_retries_once_and_does_not_replace_network_rotation(tmp_path):
    ledger = Ledger(tmp_path)
    req = promotion_plan(ledger, 0)[0]
    failed = {'next_store_offset': 4, 'branches': [{'store_id': 'd', 'state': 'unavailable'}]}
    advance_promotion(ledger, req, failed)
    advance_promotion(ledger, req, failed)
    queued = ledger.scan_position('dixy')['pages']
    assert len(queued) == 1 and queued[0]['id'] == 'd' and queued[0]['retry_after'] > 0
    assert promotion_plan(ledger, 0)[0]['store_offset'] == 4
    assert promotion_plan(ledger, 1)[1]['source'] == 'perekrestok'


def test_poller_reuses_existing_job_after_transient_failures(monkeypatch):
    from grocery import deal_watch
    monkeypatch.setattr(deal_watch.time, 'sleep', lambda _: None)
    requests = []

    def request(req):
        requests.append((req.method, req.url.path))
        if len(requests) == 1:
            raise httpx.ReadTimeout('temporary')
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={'status':'complete','items':[]})

    with httpx.Client(base_url='http://127.0.0.1:8847', transport=httpx.MockTransport(request)) as client:
        assert wait_job(client, {'status':'running','job_id':'same'}, '/jobs/', 3)['status']=='complete'
    assert requests == [('GET', '/jobs/same')]*3


def test_catalog_startup_failure_is_recorded_without_rewriting_saved_checks(tmp_path, monkeypatch):
    from grocery import proxy

    def startup():
        raise proxy.CatalogStartupError('catalog_process_exited', 'private details')

    monkeypatch.setattr(proxy, 'ensure_server', startup)
    ledger = Ledger(tmp_path)
    earlier = ledger.start_run()
    ledger.finish_run(earlier, 'partial', {'wishlist_check_status':'complete'})
    ledger.compare([offer()], {'items': []})
    with pytest.raises(proxy.CatalogStartupError):
        run(tmp_path)
    pending = ledger.pending()
    assert pending['last_run']['status']=='error'
    assert pending['last_run']['phase']=='startup'
    assert pending['last_run']['error_code']=='catalog_process_exited'
    assert pending['last_successful_run']['status']=='partial'
    assert 'private details' not in pending['last_run']['summary']
    assert len(pending['new_deals'])==1


def test_local_health_does_not_launch_over_another_service(monkeypatch):
    from grocery import proxy
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={'service':'other'}))
    client = httpx.Client(base_url=proxy.BASE, transport=transport)
    monkeypatch.setattr(proxy.httpx, 'Client', lambda **_: client)

    def unexpected_spawn(*args, **kwargs):
        pytest.fail('A process was started over the existing listener')

    monkeypatch.setattr(proxy.subprocess, 'Popen', unexpected_spawn)
    with pytest.raises(proxy.CatalogStartupError, match='другой сервис'):
        proxy.ensure_server()


def test_slow_existing_listener_recovers_without_spawning(tmp_path, monkeypatch):
    from grocery import proxy

    checks = []
    def handle(request):
        checks.append(request.url.path)
        if len(checks) < 3:
            raise httpx.ReadTimeout('busy after reboot', request=request)
        return httpx.Response(200, json={'service':'grocery-finder','ok':True})

    client = httpx.Client(base_url=proxy.BASE, transport=httpx.MockTransport(handle))
    monkeypatch.setattr(proxy, 'ROOT', tmp_path)
    monkeypatch.setattr(proxy.httpx, 'Client', lambda **_: client)
    monkeypatch.setattr(proxy.subprocess, 'Popen', lambda *_a, **_kw: pytest.fail('Existing listener'))
    proxy.ensure_server()
    assert checks == ['/health'] * 3


def test_cold_start_survives_the_previous_twelve_second_limit(monkeypatch):
    from grocery import proxy

    clock = [0.]
    class Process:
        def poll(self):
            return None

        def terminate(self):
            pytest.fail('Healthy process should keep starting')

    monkeypatch.setattr(proxy.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(proxy.time, 'sleep', lambda delay: clock.__setitem__(0, clock[0]+delay))
    monkeypatch.setattr(proxy, '_catalog_ready', lambda client: clock[0]>=18.)
    proxy._wait_for_catalog(None, Process())
    assert 18. <= clock[0] < proxy.STARTUP_SECONDS


@pytest.mark.parametrize('existing_format', [None,'manual','compact','original'])
def test_daily_run_saves_report_separately_from_unread_events(tmp_path, monkeypatch, existing_format):
    import json
    from grocery import deal_watch, proxy

    runtime = tmp_path / '.runtime'
    runtime.mkdir()
    earlier = offer('earlier', name='Чай 100г')
    incoming = offer('incoming', name='Сыр 100г')
    Ledger(runtime).compare([earlier], {'items':[]})
    calls = []
    wishlist_starts = []

    def request(req):
        calls.append((req.method, req.url.path))
        if req.url.path == '/api/wishlist/refresh':
            assert 'preserve_choices' not in req.url.params
            query = str(req.url.params)
            wishlist_starts.append((query,req.headers['Idempotency-Key']))
            if existing_format in {'compact','original'} and 'reuse_recent_checks' in req.url.params:
                return httpx.Response(409)
            if existing_format=='original' and 'compact' in req.url.params:
                return httpx.Response(409)
            return httpx.Response(200, json={'status':'running','job_id':'wishes'})
        if req.url.path == '/api/wishlist/jobs/wishes':
            if calls.count(('GET',req.url.path)) == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={'status':'complete','items':[],'counts':{'wishlist':0}})
        if req.url.path == '/api/catalog-queue':
            return httpx.Response(200, json={})
        if req.url.path == '/api/promotion-scan-jobs/start':
            return httpx.Response(200, json={'status':'complete','offers':[incoming]})
        pytest.fail(f'Unexpected request: {req.method} {req.url.path}')

    client = httpx.Client(base_url=proxy.BASE, transport=httpx.MockTransport(request))
    monkeypatch.setattr(proxy, 'ensure_server', lambda: None)
    monkeypatch.setattr(deal_watch.httpx, 'Client', lambda **_: client)
    monkeypatch.setattr(deal_watch.time, 'sleep', lambda _: None)
    monkeypatch.setattr(deal_watch, 'plan', lambda _: [])
    monkeypatch.setattr(deal_watch, 'promotion_plan', lambda *_: [{'source':'magnit'}])
    run(runtime,scheduled=existing_format!='manual')

    saved = json.loads((runtime / 'deal-watch-latest.json').read_text())
    assert saved['last_run']['status'] == 'complete'
    assert len(saved['new_deals']) == 2
    new, = (o for o in saved['new_deals'] if o['event_id'] in saved['new_deals_this_check'])
    assert new['id'] == 'incoming'
    assert (tmp_path / saved['new_deals_report'].lstrip('/')).is_file()
    requested = ['compact=true&reuse_recent_checks=true'] if existing_format!='manual' else ['compact=true']
    if existing_format in {'compact','original'}:
        requested.append('compact=true')
    if existing_format=='original':
        requested.append('')
    assert [query for query,_ in wishlist_starts]==requested
    assert len({key for _,key in wishlist_starts})==1


def test_manual_wishlist_run_keeps_its_counts_and_the_scheduled_miss(tmp_path, monkeypatch):
    from grocery import deal_watch, proxy

    clock = datetime(2026, 12, 2, 7, 40, tzinfo=timezone.utc)
    monkeypatch.setattr(deal_watch, 'now', lambda: (clock - timedelta(days=1)).isoformat())
    ledger = Ledger(tmp_path)
    scheduled = ledger.start_run()
    ledger.finish_run(scheduled, 'complete', {'scope': 'daily'})
    monkeypatch.setattr(deal_watch, 'now', lambda: clock.isoformat())
    daily_check = deal_watch.daily_check
    monkeypatch.setattr(deal_watch, 'daily_check', lambda row: daily_check(row, clock))

    def request(req):
        assert req.method == 'POST' and req.url.path == '/api/wishlist/refresh'
        return httpx.Response(200, json={
            'status': 'complete', 'items': [],
            'check_summary': {'selected_at_start': 3, 'read': 2, 'unverified': 1,
                              'archived': 2, 'outcomes': {'one': 'archived_terms_changed'}},
        })

    client = httpx.Client(base_url=proxy.BASE, transport=httpx.MockTransport(request))
    monkeypatch.setattr(proxy, 'ensure_server', lambda: None)
    monkeypatch.setattr(deal_watch.httpx, 'Client', lambda **_: client)
    run(tmp_path, wishlist_only=True)
    ledger.compare([], {'items': []})

    pending = ledger.pending()
    manual = pending['last_manual_wishlist_run']
    assert manual['scope'] == 'wishlist_only' and manual['status'] == 'partial'
    assert manual['wishlist_run_summary']['check_scope'] == {
        'selected_at_start': 3, 'read': 2, 'unverified': 1, 'archived': 2,
    }
    assert 'check_scope' not in pending['wishlist_summary']
    assert pending['last_run']['run_id'] == scheduled
    assert pending['scheduled_check_overdue'] is True
    assert not (tmp_path / 'deal-watch-latest.json').exists()
