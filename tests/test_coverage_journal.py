import json
import sqlite3
import time
import pytest

from grocery.coverage import merge_observations, saved_check
from grocery.coverage_journal import CoverageJournal, load_journal
from grocery.models import Offer, SearchRequest, SourceResult, Store

STAMP='2026-11-15T10:00:00Z'


def sample():
    store=Store(id='37',name='Сеть',address='Москва, Тестовая улица, 1',latitude=55.822,longitude=37.641)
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


def test_price_example_keeps_expiry_as_separate_field(tmp_path):
    journal=CoverageJournal(tmp_path)
    result=sample()
    expires='2026-11-15T12:00:00Z'
    result.offers[0].price_valid_until=expires
    journal.record(SearchRequest(query='молоко'),result)
    quote=load_journal(journal.path)['branches']['pyaterochka:37']['last_price_example']
    assert quote['observed_at']==STAMP and quote['price_valid_until']==expires


def test_direct_price_survives_newer_promotion_in_same_response_and_later(tmp_path):
    from grocery.coverage_scope import direct_price_sample
    import time

    request=SearchRequest(query='молоко')
    base=sample()
    catalog=base.offers[0].model_copy(update={'sales_channel':'direct','price_rub':85})
    promotion=catalog.model_copy(update={'id':'published','sales_channel':'edadeal','price_rub':69,
                                         'observed_at':'2026-11-15T10:01:00Z'})
    journal=CoverageJournal(tmp_path)
    journal.record(request,base.model_copy(update={'offers':[promotion,catalog]}))
    result=journal.data['branches']['pyaterochka:37']
    assert result['last_price_example']['sales_channel']=='edadeal'
    assert result['last_direct_price_example']['observed_at']==STAMP
    direct=direct_price_sample(result,now=time.time())
    assert direct['price_rub']==85

    saved=journal.data
    del saved['branches']['pyaterochka:37']['last_direct_price_example']
    saved['branches']['pyaterochka:37']['last_price_example']=direct
    journal.path.write_text(json.dumps(saved,ensure_ascii=False))  # Journal left by the existing release.
    journal.record(request,base.model_copy(update={'offers':[promotion]}))
    assert journal.data['branches']['pyaterochka:37']['last_direct_price_example']==direct

    address=base.stores[0]
    coverage={'latitude':address.latitude,'longitude':address.longitude,'radius_m':5000,'stores':[]}
    merge_observations(coverage,journal.data)
    row,=coverage['stores']
    assert row['last_price_example']['price_rub']==69
    assert row['last_direct_price_example']==direct


def test_magnit_promotions_keep_the_ordinary_address_price_and_original_date(tmp_path):
    from grocery.coverage_scope import direct_price_sample

    base = sample()
    ordinary = base.offers[0].model_copy(update={'source':'magnit','sales_channel':'magnit_in_store'})
    journal = CoverageJournal(tmp_path)
    query = SearchRequest(query='молоко')
    journal.record(query,base.model_copy(update={'source':'magnit','offers':[ordinary]}))
    promo = ordinary.model_copy(update={'id':'sale','price_rub':65,'observed_at':'2026-11-15T11:00:00Z'})
    journal.record(query,base.model_copy(update={'source':'magnit','offers':[promo], 'observed_at':promo.observed_at,
                   'browser_evidence':{'scope':'native_catalog_pages'}}))
    branch = journal.data['branches']['magnit:37']
    assert branch['last_price_example']['price_rub'] == 65
    assert direct_price_sample(branch,now=time.time())['observed_at'] == STAMP


@pytest.mark.parametrize('matches', [True, False])
def test_saved_magnit_price_is_reclassified_only_with_an_exact_promotion_receipt(tmp_path, matches):
    from grocery.coverage_scope import direct_price_sample
    from grocery.jobs import SearchJobs

    journal = CoverageJournal(tmp_path)
    base = sample()
    query = SearchRequest(query='молоко')
    offer = base.offers[0].model_copy(update={'source':'magnit','sales_channel':'magnit_in_store'})
    journal.record(query,base.model_copy(update={'source':'magnit','offers':[offer]}))
    legacy = journal.data['branches']['magnit:37']
    assert legacy['last_direct_price_example'] == legacy['last_price_example']
    jobs = tmp_path / 'promotion-jobs.sqlite3'
    SearchJobs(None, storage_path=jobs)
    quote = offer.model_dump()
    if not matches:
        quote['store']['address'] = 'Москва, Тестовая улица, 9'
    receipt = {'status':'complete','source':'magnit','scope':'native_catalog_pages','offers':[quote]}
    with sqlite3.connect(jobs) as db:
        db.execute('INSERT INTO jobs VALUES (?,?,?,?,?)', ('saved','finished',json.dumps(receipt),time.time(),0))
    jobs_bytes = jobs.read_bytes()
    journal.record(query,base)
    fresh = journal.data['branches']['magnit:37']
    assert jobs.read_bytes() == jobs_bytes
    assert fresh['last_price_example']['observed_at'] == legacy['last_price_example']['observed_at']
    assert fresh['last_price_example']['price_rub'] == legacy['last_price_example']['price_rub']
    if matches:
        assert fresh['last_price_example']['scope'] == 'native_catalog_pages'
        assert direct_price_sample(fresh,now=time.time()) is None
        data = {'latitude':offer.store.latitude,'longitude':offer.store.longitude,'radius_m':1000,'stores':[]}
        merge_observations(data,{'branches':{'magnit:37':fresh}})
        assert data['stores'][0]['catalog_scope'] == 'Опубликованные акции'
    else:
        assert fresh == legacy
    saved = journal.data
    journal.record(query,base)
    assert journal.data == saved


def test_unscoped_excluded_and_stock_only_do_not_create_price_evidence(tmp_path):
    journal=CoverageJournal(tmp_path);req=SearchRequest(query='молоко')
    for field,value in [('store_context_verified',False),('fulfillment','delivery_candidate'),('sales_channel','yandex_eda')]:
        result=sample();setattr(result.offers[0],field,value);journal.record(req,result)
    result=sample();result.offers=[];journal.record(req,result)
    assert not journal.data['branches']


@pytest.mark.parametrize('state',['empty_catalog','context_mismatch','prices_unpublished'])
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


def test_overlay_uses_home_coordinates_and_exact_branch_ids(tmp_path):
    journal=CoverageJournal(tmp_path);result=sample();journal.record(SearchRequest(query='молоко'),result)
    far=result.model_copy(deep=True);far.stores[0].id='pokra';far.offers[0].store=far.stores[0]
    far.stores[0].latitude=55.75444;far.stores[0].longitude=37.64861;far.stores[0].distance_m=5
    journal.record(SearchRequest(query='молоко'),far)
    store=result.stores[0]
    data=dict(latitude=store.latitude,longitude=store.longitude,radius_m=3000,stores=[
        dict(source='pyaterochka',id='37',address=store.address,latitude=store.latitude,longitude=store.longitude,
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
    assert branch['last_catalog_read']['observed_at'] == STAMP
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
    store = old.stores[0].model_copy(update={'address':'Москва, Тестовая улица, 2','longitude':37.643})
    new = SourceResult(source=old.source,status='partial',stores=[store],observed_at='2026-11-15T11:00:00Z',
        browser_evidence={'branches':[{'store_id':store.id,'state':'no_matches'}]})
    journal.record(req,new)
    journal.record(req,old)
    branch = journal.data['branches']['pyaterochka:37']
    assert branch['store']['address']==store.address and branch['previous_address']==old.stores[0].address
    assert 'last_price_example' not in branch
    assert 'last_direct_price_example' not in branch
    record={'source':'pyaterochka',**old.stores[0].model_dump(),'distance_m':10,'evidence':'historical_sample',
            'observed_at':STAMP,'last_price_example':{'id':old.offers[0].id,'name':old.offers[0].name,
            'price_rub':80,'price_is_reference_only':False,'observed_at':STAMP}}
    data={'latitude':old.stores[0].latitude,'longitude':old.stores[0].longitude,'radius_m':3000,'stores':[record]}
    merge_observations(data,journal.data)
    assert data['stores'][0]['address']==store.address and not data['stores'][0].get('last_price_example')
    historical=PriceHistory(tmp_path)
    with sqlite3.connect(historical.path) as db:
        db.executemany('INSERT INTO prices VALUES(?,?,?)',[(key(old.offers[0]),
            f'2026-11-{day:02d}T10:00:00+00:00',80) for day in (12,13,14)])
    latest = old.offers[0].model_copy(update={'store':store,'observed_at':'2026-11-16T10:00:00+00:00'})
    assert historical.summarize(latest)['observed_days']==0
    assert historical.summarize(old.offers[0])['status']=='store_context_changed'
