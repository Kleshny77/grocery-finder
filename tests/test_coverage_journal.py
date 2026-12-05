from datetime import datetime, timedelta, timezone
import json
import sqlite3
import zlib

import pytest

from grocery.coverage import describe_price_scopes, merge_observations, saved_check, summarize_scoped_prices
from grocery.coverage_journal import CoverageJournal, load_journal
from grocery.jobs import COMPRESSED_JOB_PREFIX, SearchJobs
from grocery.models import Offer, SearchRequest, SourceResult, Store

STAMP='2026-11-15T10:00:00Z'


def sample():
    store=Store(id='37',name='Сеть',address='Москва, Амурская 1А к3',latitude=55.80835,longitude=37.76008)
    offer=Offer(id='37:sku',source='pyaterochka',name='Молоко 1 л',price_rub=80,
        fulfillment='pickup',store=store,store_context_verified=True,observed_at=STAMP)
    return SourceResult(source='pyaterochka',status='ok',offers=[offer],stores=[store],observed_at=STAMP)


def test_restart_failure_and_cache_preserve_original_price_time(tmp_path):
    req=SearchRequest(query='молоко');result=sample()
    journal=CoverageJournal(tmp_path);journal.record(req,result)
    restarted=CoverageJournal(tmp_path)
    failed=SourceResult(source='pyaterochka',status='network_blocked',stores=result.stores,
        observed_at='2026-11-15T11:00:00Z',browser_evidence={'branches':[dict(store_id='37',state='unavailable')]})
    restarted.record(req,failed)
    data=load_journal(restarted.path);entry=data['branches']['pyaterochka:37']
    assert entry['last_price_example']['observed_at']==STAMP
    assert entry['last_attempt']['state']=='unavailable'
    result.cache_hit=True;result.observed_at='2026-11-15T12:00:00Z'
    restarted.record(req,result)
    assert load_journal(restarted.path)==data
    assert restarted.path.stat().st_mode & 0o777 == 0o600
    assert saved_check(data['networks']['pyaterochka'])['status']=='Сайт отказал в доступе'


def test_unscoped_excluded_and_stock_only_do_not_create_price_evidence(tmp_path):
    journal=CoverageJournal(tmp_path);req=SearchRequest(query='молоко')
    for field,value in [('store_context_verified',False),('fulfillment','delivery_candidate'),('sales_channel','yandex_eda')]:
        result=sample();setattr(result.offers[0],field,value);journal.record(req,result)
    result=sample();result.offers=[];journal.record(req,result)
    assert not journal.data['branches']


def test_latest_prices_stay_available_per_allowed_channel(tmp_path):
    journal=CoverageJournal(tmp_path)
    req=SearchRequest(query='молоко')
    result=sample()
    journal.record(req,result)
    promotion=result.model_copy(deep=True)
    promotion.observed_at='2026-11-15T11:00:00Z'
    offer=promotion.offers[0]
    offer.sales_channel='edadeal'
    offer.observed_at=promotion.observed_at
    offer.price_rub=70
    journal.record(req,promotion)
    latest=journal.data['branches']['pyaterochka:37']
    assert latest['last_price_example']['sales_channel']=='edadeal'
    assert latest['last_prices_by_channel']['direct']['price_rub']==80
    assert latest['last_prices_by_channel']['edadeal']['price_rub']==70
    before=journal.path.read_bytes()
    promotion.browser_evidence['catalog_channel']='yandex_eda'
    journal.record(req,promotion)
    assert journal.path.read_bytes()==before


@pytest.mark.parametrize('state',['empty_catalog','context_mismatch','prices_unpublished','prices_unverified'])
def test_empty_or_wrong_catalog_records_attempt_without_erasing_price(tmp_path,state):
    journal=CoverageJournal(tmp_path);req=SearchRequest(query='молоко');result=sample()
    journal.record(req,result)
    failed=SourceResult(source=result.source,status='partial',stores=result.stores,
        browser_evidence={'branches':[{'store_id':'37','state':state}]})
    journal.record(req,failed)
    entry=load_journal(journal.path)['branches']['pyaterochka:37']
    assert entry['last_attempt']['state']==state
    assert entry['last_price_example']['observed_at']==STAMP
    other=CoverageJournal(tmp_path/'empty');other.path.parent.mkdir()
    other.record(req,failed)
    assert 'last_price_example' not in other.data['branches']['pyaterochka:37']


def test_unpriced_scanner_candidates_keep_reason_without_recording_a_price(tmp_path):
    journal = CoverageJournal(tmp_path)
    store = sample().stores[0]
    journal.record(SearchRequest(query='молоко'), SourceResult(source='auchan', status='partial', stores=[store],
        browser_evidence={'branches':[{'store_id':store.id, 'state':'prices_unverified',
            'sales_channel':'auchan_store_scanner', 'price_failures':{'scanner_ean_not_found':2}}]}))
    entry = load_journal(journal.path)['branches'][f'auchan:{store.id}']
    assert entry['last_attempt']['price_failures'] == {'scanner_ean_not_found':2}
    assert 'last_price_example' not in entry and 'last_catalog_read' not in entry


def test_overlay_uses_home_coordinates_and_exact_branch_ids(tmp_path):
    journal=CoverageJournal(tmp_path);result=sample();journal.record(SearchRequest(query='молоко'),result)
    home = result.stores[0]
    far=result.model_copy(deep=True);far.stores[0].id='pokra';far.offers[0].store=far.stores[0]
    far.stores[0].longitude=home.longitude+0.1;far.stores[0].distance_m=5
    journal.record(SearchRequest(query='молоко'),far)
    data=dict(latitude=home.latitude,longitude=home.longitude,radius_m=3000,stores=[
        dict(source='pyaterochka',id='37',address='А',latitude=home.latitude,longitude=home.longitude,
            distance_m=1,evidence='official_locator',observed_at=None)])
    merge_observations(data,journal.data);merge_observations(data,journal.data)
    assert len(data['stores'])==1
    assert data['stores'][0]['evidence']=='sample_prices'
    assert data['stores'][0]['observed_at']==STAMP
    assert data['stores'][0]['last_price_example']['price_rub']==80


def test_failed_retry_does_not_erase_read_without_discount(tmp_path):
    journal = CoverageJournal(tmp_path)
    req = SearchRequest(query='акции')
    store = sample().stores[0]
    stamp = '2026-11-15T11:00:00Z'
    journal.record(req, SourceResult(source='magnit', status='partial', stores=[store],
        observed_at=STAMP, browser_evidence={'branches': [{'store_id': store.id,
            'state': 'read_no_discounts', 'scan': {'pages_read': 2}}]}))
    journal.record(req, SourceResult(source='magnit', status='error', stores=[store],
        observed_at=stamp, browser_evidence={'branches': [{'store_id': store.id,
            'state': 'unavailable', 'scan': {'pages_read': 0}}]}))
    branch = load_journal(journal.path)['branches']['magnit:37']
    assert branch['last_attempt']['state'] == 'unavailable'
    assert branch['last_promotion_read']['observed_at'] == STAMP
    assert 'last_catalog_read' not in branch
    assert branch['last_promotion_scan']['pages_read'] == 2
    assert 'last_price_example' not in branch


def test_branch_move_clears_old_price_without_losing_provenance(tmp_path):
    from grocery.price_history import PriceHistory
    import sqlite3
    from grocery.price_history import key

    req = SearchRequest(query='молоко')
    journal = CoverageJournal(tmp_path)
    old = sample()
    journal.record(req,old)
    store = old.stores[0].model_copy(update={'address':'Москва, Амурская 2 к1','longitude':37.762})
    new = SourceResult(source=old.source,status='partial',stores=[store],observed_at='2026-11-15T11:00:00Z',
        browser_evidence={'branches':[{'store_id':store.id,'state':'no_matches'}]})
    journal.record(req,new)
    journal.record(req,old)
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['store']['address']==store.address and branch['previous_address']==old.stores[0].address
    assert 'last_price_example' not in branch
    record={'source':'pyaterochka',**old.stores[0].model_dump(),'distance_m':10,'evidence':'historical_sample',
            'observed_at':STAMP,'last_price_example':{'id':old.offers[0].id,'name':old.offers[0].name,
            'price_rub':80,'price_is_reference_only':False,'observed_at':STAMP}}
    data={'latitude':55.80835,'longitude':37.76008,'radius_m':3000,'stores':[record]}
    merge_observations(data,journal.data)
    assert data['stores'][0]['address']==store.address and not data['stores'][0].get('last_price_example')
    historical=PriceHistory(tmp_path)
    with sqlite3.connect(historical.path) as db:
        db.executemany('INSERT INTO prices VALUES(?,?,?)',[(key(old.offers[0]),
            f'2026-11-{day:02d}T10:00:00+00:00',80) for day in (12,13,14)])
    latest = old.offers[0].model_copy(update={'store':store,'observed_at':'2026-11-16T10:00:00+00:00'})
    assert historical.summarize(latest)['observed_days']==0
    assert historical.summarize(old.offers[0])['status']=='store_context_changed'


@pytest.mark.parametrize('channel,scope', [('edadeal', None), ('direct', 'published_promotions')])
def test_empty_promotions_keep_catalog_time_and_record_the_native_branch_clock(tmp_path, channel, scope):
    journal = CoverageJournal(tmp_path)
    req = SearchRequest(query='молоко')
    journal.record(req, sample())
    branch_stamp = '2026-11-15T11:00:00Z'
    evidence = {'catalog_channel': channel, 'branches': [
        {'store_id': '37', 'state': 'no_matches', 'observed_at': branch_stamp}]}
    if scope:
        evidence['scope'] = scope
    result = SourceResult(source='pyaterochka', status='partial', stores=sample().stores,
                          observed_at='2026-11-15T12:00:00Z', browser_evidence=evidence)
    journal.record(req, result)
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['last_catalog_read']['observed_at'] == STAMP
    assert branch['last_catalog_read']['price_scope'] == 'branch_catalog'
    assert branch['last_promotion_read']['observed_at'] == branch_stamp
    assert branch['last_promotion_read']['sales_channel'] == channel
    assert branch['last_promotion_read']['read_method'] == 'api'
    assert branch['last_promotion_read']['price_scope'] == 'promotions'
    if scope:
        assert branch['last_promotion_read']['scope'] == scope
    assert branch['last_price_example']['observed_at'] == STAMP


def test_recognized_empty_promotion_feed_does_not_need_a_priced_offer(tmp_path):
    journal = CoverageJournal(tmp_path)
    result = SourceResult(source='perekrestok', status='partial', stores=sample().stores,
        observed_at=STAMP, browser_evidence={'catalog_channel': 'edadeal', 'scope': 'published_promotions'})
    journal.record(SearchRequest(query='творог'), result)
    branch = journal.data['branches']['perekrestok:37']
    assert branch['last_promotion_read']['observed_at'] == STAMP
    assert branch['last_promotion_read']['state'] == 'no_matches'
    assert 'last_catalog_read' not in branch and 'last_price_example' not in branch


@pytest.mark.parametrize('direct_status,method', [('partial', 'native_browser'), ('network_blocked', 'access_check')])
def test_mixed_channels_use_their_own_branch_scope_and_dates_even_when_aggregate_is_access_only(tmp_path, direct_status, method):
    journal = CoverageJournal(tmp_path)
    req = SearchRequest(query='творог')
    catalog_stamp, promotion_stamp = '2026-11-15T11:00:00Z', '2026-11-15T11:01:00Z'
    result = SourceResult(source='perekrestok', status='partial', read_method='access_check',
        stores=sample().stores, observed_at='2026-11-15T12:00:00Z', browser_evidence={
            'branches': [{'store_id': '37', 'state': 'no_matches', 'sales_channel': 'edadeal'}],
            'channel_results': [
                {'sales_channels': ['direct'], 'status': direct_status, 'read_method': method,
                 'observed_at': catalog_stamp, 'branches': [{'store_id': '37',
                    'state': 'no_matches' if direct_status == 'partial' else 'unavailable'}]},
                {'sales_channels': [], 'status': 'partial', 'read_method': 'api', 'observed_at': promotion_stamp,
                 'branches': [{'store_id': '37', 'sales_channel': 'edadeal', 'state': 'no_matches'}]},
            ]})
    journal.record(req, result)
    branch = journal.data['branches']['perekrestok:37']
    assert branch['last_promotion_read']['observed_at'] == promotion_stamp
    assert branch['last_promotion_read']['sales_channel'] == 'edadeal'
    if direct_status == 'partial':
        assert branch['last_catalog_read']['observed_at'] == catalog_stamp
        assert branch['last_catalog_read']['sales_channel'] == 'direct'
    else:
        assert 'last_catalog_read' not in branch


def test_legacy_promotion_catalog_read_is_reinterpreted_without_writing_or_retiming(tmp_path):
    journal = CoverageJournal(tmp_path)
    old_attempt = {'state': 'no_matches', 'observed_at': STAMP, 'query': 'молоко', 'sales_channel': 'edadeal'}
    disk = {'version': 2, 'networks': {}, 'branches': {'pyaterochka:37': {
        'source': 'pyaterochka', 'last_catalog_read': old_attempt, 'last_attempt': old_attempt.copy()}}}
    journal.path.write_text(json.dumps(disk))
    before = journal.path.read_bytes()
    interpreted = journal.data['branches']['pyaterochka:37']
    assert 'last_catalog_read' not in interpreted
    assert interpreted['last_promotion_read']['observed_at'] == STAMP
    assert interpreted['last_promotion_read']['sales_channel'] == 'edadeal'
    assert interpreted['last_promotion_read']['price_scope'] == 'promotions'
    assert journal.path.read_bytes() == before
    assert journal.data['branches']['pyaterochka:37'] == interpreted


def test_legacy_interpretation_does_not_borrow_channel_from_a_later_promotion(tmp_path):
    journal = CoverageJournal(tmp_path)
    original = {'state': 'no_matches', 'observed_at': STAMP, 'query': 'молоко'}
    later = {'state': 'offers', 'observed_at': '2026-11-15T11:00:00Z', 'sales_channel': 'edadeal'}
    journal.path.write_text(json.dumps({'version': 2, 'networks': {}, 'branches': {
        'pyaterochka:37': {'source': 'pyaterochka', 'last_catalog_read': original, 'last_attempt': later}}}))
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['last_catalog_read']['observed_at'] == STAMP
    assert branch['last_catalog_read']['price_scope'] == 'unknown'
    assert 'sales_channel' not in branch['last_catalog_read']
    assert 'last_promotion_read' not in branch


def test_unknown_transport_only_read_does_not_become_a_catalog_read(tmp_path):
    journal = CoverageJournal(tmp_path)
    result = SourceResult(source='perekrestok', status='partial', stores=sample().stores,
        observed_at=STAMP, browser_evidence={'branches': [{'store_id': '37', 'state': 'no_matches'}]})
    journal.record(SearchRequest(query='творог'), result)
    branch = journal.data['branches']['perekrestok:37']
    assert branch['last_attempt']['price_scope'] == 'unknown'
    assert 'last_catalog_read' not in branch and 'last_promotion_read' not in branch


def test_price_example_keeps_expiry_audience_and_scope_when_later_reads_fail(tmp_path):
    journal = CoverageJournal(tmp_path)
    req = SearchRequest(query='молоко')
    result = sample()
    expiry = '2099-12-31T23:59:59Z'
    result.offers[0].price_valid_until = expiry
    journal.record(req, result)
    failed = SourceResult(source=result.source, status='network_blocked', stores=result.stores,
        observed_at='2026-11-15T11:00:00Z', browser_evidence={'branches': [
            {'store_id': '37', 'state': 'unavailable', 'sales_channel': 'direct'}]})
    journal.record(req, failed)
    branch = journal.data['branches']['pyaterochka:37']
    price = branch['last_price_example']
    assert price['observed_at'] == STAMP and price['price_valid_until'] == expiry
    assert price['price_audience'] == result.offers[0].price_audience and price['price_scope'] == 'branch_catalog'
    assert branch['last_prices_by_channel']['direct']['price_valid_until'] == expiry
    assert branch['last_catalog_read']['observed_at'] == STAMP


def test_direct_catalog_and_direct_promotions_preserve_separate_price_scopes(tmp_path):
    journal = CoverageJournal(tmp_path)
    req = SearchRequest(query='молоко')
    ordinary = sample()
    journal.record(req, ordinary)
    promotion = sample()
    promotion.observed_at = promotion.offers[0].observed_at = '2026-11-15T11:00:00Z'
    promotion.offers[0].price_rub = 65
    promotion.browser_evidence = {'catalog_channel': 'direct', 'scope': 'published_promotions'}
    journal.record(req, promotion)
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['last_prices_by_channel']['direct']['price_rub'] == 65
    assert branch['last_prices_by_scope']['branch_catalog']['price_rub'] == 80
    assert branch['last_prices_by_scope']['branch_catalog']['observed_at'] == STAMP
    assert branch['last_prices_by_scope']['promotions']['price_rub'] == 65
    assert branch['last_prices_by_scope']['promotions']['observed_at'] == promotion.observed_at
    assert branch['last_catalog_read']['observed_at'] == STAMP
    assert branch['last_promotion_read']['observed_at'] == promotion.observed_at
    journal.record(req, ordinary)
    replay = journal.data['branches']['pyaterochka:37']
    assert replay['last_prices_by_scope'] == branch['last_prices_by_scope']
    assert replay['last_promotion_read'] == branch['last_promotion_read']


def test_native_magnit_promotion_walk_does_not_replace_the_ordinary_price_sample(tmp_path):
    journal = CoverageJournal(tmp_path)
    req = SearchRequest(query='молоко')
    ordinary = sample()
    ordinary.source = ordinary.offers[0].source = 'magnit'
    ordinary.offers[0].sales_channel = 'magnit_in_store'
    ordinary.offers[0].price_context_method = 'native_store_listing'
    ordinary.browser_evidence = {'catalog_channel':'magnit_in_store','scope':'published_product_category'}
    journal.record(req,ordinary)

    discounts = ordinary.model_copy(deep=True)
    discounts.observed_at = discounts.offers[0].observed_at = '2026-11-15T11:00:00Z'
    discounts.offers[0].price_rub = 65
    discounts.browser_evidence['scope'] = 'native_catalog_pages'
    journal.record(req,discounts)
    branch = journal.data['branches']['magnit:37']
    assert branch['last_catalog_read']['observed_at'] == STAMP
    assert branch['last_promotion_read']['observed_at'] == discounts.observed_at
    assert branch['last_prices_by_scope']['branch_catalog']['price_rub'] == 80
    assert branch['last_prices_by_scope']['promotions']['price_rub'] == 65


def test_legacy_magnit_promotion_recovery_requires_exact_receipts_and_preserves_ordinary_prices(tmp_path):
    clock = datetime.now(timezone.utc)
    observed_at = (clock - timedelta(hours=1)).isoformat()
    ordinary_at = (clock - timedelta(hours=2)).isoformat()
    journal = CoverageJournal(tmp_path)
    jobs_path = tmp_path / 'promotion-jobs.sqlite3'
    SearchJobs(None, storage_path=jobs_path)
    cases = ('promotion', 'ordinary_and_promotion', 'wrong_store', 'wrong_address', 'wrong_time',
             'wrong_sku', 'wrong_amount', 'wrong_basis', 'running_job', 'failed_receipt', 'other_job_scope', 'explicit_scope')
    branches = {}
    quotes = {}

    def save_receipt(case, offer, *, state='finished', status='complete', scope='native_catalog_pages', compressed=False):
        data = {'status':status, 'source':'magnit', 'sales_channel':'magnit_in_store', 'scope':scope,
                'offers':[offer], 'observed_at':clock.isoformat()}
        encoded = json.dumps(data, ensure_ascii=False)
        if compressed:
            encoded = COMPRESSED_JOB_PREFIX + zlib.compress(encoded.encode())
        with sqlite3.connect(jobs_path) as db:
            db.execute('INSERT INTO jobs VALUES (?,?,?,?,?)', (case, state, encoded, clock.timestamp(), 0))

    for number, case in enumerate(cases, start=501):
        store = sample().stores[0].model_copy(update={'id':str(number), 'address':f'Москва, Амурская улица, {number}, к 3'})
        quote = {'id':'1000000001', 'name':'Молоко 1 л', 'price_rub':65.0, 'price_basis':'package',
                 'observed_at':observed_at, 'sales_channel':'magnit_in_store', 'price_is_reference_only':False,
                 'price_audience':'public', 'price_context_method':'native_store_listing'}
        if case == 'explicit_scope':
            quote['scope'] = 'published_product_category'
        branch_prices = {'branch_catalog':quote.copy()}
        if case == 'ordinary_and_promotion':
            branch_prices['branch_catalog'] = {**quote, 'price_rub':80.0, 'observed_at':ordinary_at,
                                               'scope':'published_product_category'}
            branch_prices['limited_program'] = {**quote, 'id':'1000000002', 'observed_at':ordinary_at,
                                                'scope':'uniform_price_policy_subset', 'price_scope':'limited_program'}
        key = f'magnit:{store.id}'
        branches[key] = {'source':'magnit', 'store_id':store.id, 'store':store.model_dump(),
                         'last_price_example':quote.copy(), 'last_prices_by_channel':{'magnit_in_store':quote.copy()},
                         'last_prices_by_scope':branch_prices}

        receipt_store = store.model_dump()
        receipt_store['address'] = f'г. Москва, ул. Амурская, д. {number}, корпус 3'
        receipt = {**quote, 'source':'magnit', 'store':receipt_store, 'fulfillment':'pickup',
                   'store_context_verified':True, 'scope':None}
        quotes[case] = receipt
        receipt = {**receipt, 'store':receipt_store.copy()}
        if case == 'wrong_store':
            receipt['store']['id'] = '900'
        elif case == 'wrong_address':
            receipt['store']['address'] = f'Амурская улица, {number}, корпус 4'
        else:
            receipt.update({'wrong_time':{'observed_at':ordinary_at}, 'wrong_sku':{'id':'1000000099'},
                            'wrong_amount':{'price_rub':65.01}, 'wrong_basis':{'price_basis':'kg'}}.get(case, {}))
        save_receipt(case, receipt, state='running' if case == 'running_job' else 'finished',
                     status='failed' if case == 'failed_receipt' else 'complete',
                     scope='published_catalog' if case == 'other_job_scope' else 'native_catalog_pages',
                     compressed=case == 'promotion')

    journal.path.write_text(json.dumps({'version':2, 'branches':branches, 'networks':{}}))

    def observed_metrics(data):
        rollout = {'latitude':55.80835, 'longitude':37.76008, 'radius_m':3000, 'stores':[]}
        merge_observations(rollout, data)
        groups = []
        for row in rollout['stores']:
            describe_price_scopes(row, clock)
            groups.append([row])
        return summarize_scoped_prices(groups)

    assert observed_metrics(journal.data)['with_branch_catalog_price_within_24h'] == len(cases)
    req = SearchRequest(query='молоко')
    unrelated = SourceResult(source='pyaterochka', status='error', observed_at=clock.isoformat())
    saved_jobs = jobs_path.read_bytes()
    journal.record(req, unrelated)
    assert jobs_path.read_bytes() == saved_jobs
    migrated = journal.data
    assert migrated['magnit_promotion_scope_recovered'] is True
    assert observed_metrics(migrated)['with_branch_catalog_price_within_24h'] == len(cases) - 1
    assert observed_metrics(migrated)['with_promotions_only'] == 1
    promo = migrated['branches']['magnit:501']
    mixed = migrated['branches']['magnit:502']
    for number, row in ((501, promo), (502, mixed)):
        price = row['last_prices_by_scope']['promotions']
        assert price['price_rub'] == 65.0 and price['observed_at'] == observed_at
        assert row['last_price_example'] == row['last_prices_by_channel']['magnit_in_store'] == price
        assert row['store'] == branches[f'magnit:{number}']['store']
    assert 'branch_catalog' not in promo['last_prices_by_scope']
    for scope in ('branch_catalog', 'limited_program'):
        assert mixed['last_prices_by_scope'][scope] == branches['magnit:502']['last_prices_by_scope'][scope]
    assert all(migrated['branches'][key] == branch for key, branch in branches.items()
               if key not in {'magnit:501', 'magnit:502'})

    save_receipt('late-match', quotes['wrong_time'])
    reopened = CoverageJournal(tmp_path)
    reopened.record(req, unrelated)
    assert reopened.data == migrated


def test_mixed_aggregate_promotion_scope_is_not_assigned_to_a_native_direct_offer(tmp_path):
    journal = CoverageJournal(tmp_path)
    ordinary = sample()
    ordinary.browser_evidence = {'scope': 'published_promotions',
        'branches': [{'store_id': '37', 'state': 'offers', 'sales_channel': 'direct'}],
        'channel_results': [{'sales_channels': ['direct'], 'status': 'ok', 'read_method': 'native_browser',
                             'observed_at': STAMP, 'branches': []}]}
    journal.record(SearchRequest(query='молоко'), ordinary)
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['last_price_example']['price_scope'] == 'branch_catalog'
    assert branch['last_prices_by_scope']['branch_catalog']['price_rub'] == 80
    assert 'promotions' not in branch['last_prices_by_scope'] and 'last_promotion_read' not in branch


def test_one_batch_can_keep_two_scopes_even_when_store_and_channel_match(tmp_path):
    journal = CoverageJournal(tmp_path)
    result = sample()
    promotion = result.offers[0].model_copy(deep=True)
    promotion.id += ':promo'
    promotion.price_rub = 65
    promotion.metrics['catalog_read'] = {'scope': 'published_promotions'}
    result.offers.append(promotion)
    result.browser_evidence = {'channel_results': [
        {'sales_channels': ['direct'], 'status': 'ok', 'read_method': 'api', 'observed_at': STAMP, 'branches': []}]}
    journal.record(SearchRequest(query='молоко'), result)
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['last_prices_by_scope']['branch_catalog']['price_rub'] == 80
    assert branch['last_prices_by_scope']['promotions']['price_rub'] == 65
    assert branch['last_catalog_read']['observed_at'] == branch['last_promotion_read']['observed_at'] == STAMP


def test_district_promotions_are_recognized_from_the_declared_source_scope(tmp_path):
    result = sample()
    result.source = 'fasol'
    result.offers = []
    result.browser_evidence = {'scope': 'published_district_promotions'}
    journal = CoverageJournal(tmp_path)
    journal.record(SearchRequest(query='молоко'), result)
    branch = journal.data['branches']['fasol:37']
    assert branch['last_promotion_read']['scope'] == 'published_district_promotions'
    assert 'last_catalog_read' not in branch


def test_read_promotion_with_hidden_prices_is_still_a_promotion_read(tmp_path):
    result = sample()
    result.offers = []
    result.browser_evidence = {'catalog_channel': 'edadeal', 'scope': 'published_promotions',
        'branches': [{'store_id': '37', 'state': 'prices_hidden'}]}
    journal = CoverageJournal(tmp_path)
    journal.record(SearchRequest(query='молоко'), result)
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['last_promotion_read']['state'] == 'prices_hidden'
    assert 'last_catalog_read' not in branch and 'last_price_example' not in branch
