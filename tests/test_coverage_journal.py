import json
import pytest

from grocery.coverage import merge_observations, saved_check
from grocery.coverage_journal import CoverageJournal, load_journal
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
    data=dict(latitude=55.807946,longitude=37.770277,radius_m=3000,stores=[
        dict(source='pyaterochka',id='37',address='А',latitude=55.80835,longitude=37.76008,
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
