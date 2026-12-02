from copy import deepcopy
from datetime import datetime,timedelta,timezone
import pytest
from grocery.store_hours import opening_status,magnit_hours,dixy_hours,winelab_hours,DAYS
from grocery.models import SearchRequest,now
from grocery.perekrestok_continuation import PerekrestokContinuation
from tests.test_perekrestok_native import ROW,STORE,SELECTION
from grocery.deal_watch import Ledger
from grocery.product_identity import same_product
from tests.test_shopping_workflow import item


def test_schedule_overnight_closed_and_stale_are_distinct():
    at=datetime.fromisoformat('2026-11-16T00:30:00+03:00')
    schedule={'is24hOpen':False,'weeklySchedule':{d:{'isDayOff':False,'dailySchedule':{'openingTime':'20:00','closingTime':'02:00'}} for d in DAYS}}
    hours=magnit_hours({'timetableList':[{'key':'WORKING_TIMETABLE_TYPE_STORE','value':schedule}]})
    hours['observed_at']=(at-timedelta(minutes=10)).isoformat();store={'opening_hours':hours}
    assert opening_status(store,at)['opening_status']=='open'
    assert opening_status(store,at+timedelta(hours=3))['opening_status']=='closed'
    assert opening_status(store,at+timedelta(days=2))['opening_status']=='unknown'
    assert opening_status({})['opening_status']=='unknown'


def test_official_winelab_and_dixy_hours_do_not_infer_weekdays():
    rows=[{'weekDay':day,'closed':False,'openingTime':{'formattedHour':'10:00'},
           'closingTime':{'formattedHour':'23:00'}} for day in ('Пн','Вт','Ср','Чт','Пт','Сб','Вс')]
    details={'name':'Q587','timeZone':'3',
             'openingHours':{'weekDayOpeningList':rows,'specialDayOpeningList':[]}}
    hours=winelab_hours(details)
    observed=datetime.fromisoformat(hours['observed_at']).astimezone(timezone(timedelta(hours=3)))
    afternoon=observed.replace(hour=14) if observed.hour<=14 else observed.replace(hour=14)+timedelta(days=1)
    assert opening_status({'opening_hours':hours},afternoon)['opening_status']=='open'
    assert hours['source_url'].endswith('/stores/Q587/json')
    details['openingHours']['specialDayOpeningList']=[{'date':'exception'}]
    assert winelab_hours(details) is None
    assert dixy_hours('08 - 23') is None
    assert dixy_hours('Круглосуточно')['schedule']['is24hOpen'] is True


@pytest.mark.asyncio
async def test_perekrestok_resumes_inside_page_and_rejects_reordered_skus():
    rows=[deepcopy(ROW) for _ in range(24)]
    for i,row in enumerate(rows):row['masterData']['plu']=str(i+1000)
    state={'source':'perekrestok','query':'кола','store':STORE.model_dump(),'sap_id':'2017','next_page':1,'next_detail_offset':10,'product_ids':[str(1000+i) for i in range(24)]}
    class Reader(PerekrestokContinuation):
        def __init__(self):self.continuation_state=state
        async def rpc(self,route,method='GET',body=None):
            if route=='shop/points':return {'items':[{'id':410,'location':{'coordinates':[STORE.longitude,STORE.latitude]}}]}
            if route.startswith('delivery/'):return SELECTION
            return {'sapId':'2017','paginator':{'current':1,'nextPageExists':True},'items':rows}
    result=await Reader().read_catalog(SearchRequest(query='кола',per_source_limit=10))
    assert [offer.catalog_product_id for offer in result.offers] == [str(i) for i in range(1010, 1024)]
    cursor = result.browser_evidence['pagination'][0]
    assert (cursor['next_page'], cursor['next_detail_offset']) == (2, 0)
    rows.reverse()
    result = await Reader().read_catalog(SearchRequest(query='кола'))
    assert result.error_code == 'page_changed' and not result.offers
    assert result.browser_evidence['pagination_restart_sap_id'] == '2017'


def test_failed_run_preserves_last_success_without_claiming_new_success(tmp_path):
    ledger=Ledger(tmp_path);good=ledger.start_run();ledger.finish_run(good,'complete',{})
    bad=ledger.start_run();ledger.finish_run(bad,'error',{})
    result=ledger.pending()
    assert result['last_run']['status']=='error'
    assert result['last_successful_run']['status']=='complete'


def test_publisher_id_exact_name_matches_but_flavour_does_not():
    a=item();b=a.model_copy(deep=True);b.id='publisher-different-id';b.catalog_product_id=None
    assert same_product(a,b)
    b.name=b.name+' вишня'
    assert not same_product(a,b)
