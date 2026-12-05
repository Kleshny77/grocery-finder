import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from grocery.models import Offer, SearchRequest, Store
from grocery.offer_state import observation, price_refresh_due_at
from grocery.selected_refresh import magnit_retry_after, read_magnit, refresh


def saved_offer():
    store = Store(id='56123',name='Магнит',address='Москва, Тестовая улица, 9',latitude=55.8,longitude=37.75)
    old = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
    return Offer(source='magnit',id='1010',name='Сыр контрольный 200 г', sales_channel='magnit_in_store',
                 store=store,store_context_verified=True,amount=200,amount_unit='g',price_rub=90,observed_at=old,
                 evidence_urls=['https://magnit.ru/webgate/v2/goods/1010/stores/56123?storetype=1&catalogtype=1'])


@pytest.mark.asyncio
@pytest.mark.parametrize('target,selected', [('56123',['56123','56123']), ('112233',[])])
async def test_magnit_branch_price_search_does_not_read_neighbouring_catalogues(target, selected):
    from grocery.providers import Magnit

    reader = Magnit(None)
    store = saved_offer().store
    native_store = {'externalId':{'storeCode':store.id}, 'storeTypeV2':'MM','address':store.address,
                    'coordinates':{'latitude':store.latitude,'longitude':store.longitude}}
    neighbour = {**native_store,'externalId':{'storeCode':'55555'}}
    requested = []

    async def post(path, body):
        if path.endswith('/search/detail'):
            return {'items':[neighbour,native_store]}
        requested.append(body['storeCode'])
        return {'items':[]}

    reader.post = post
    result = await reader.search(SearchRequest(query='сыр', sources=['magnit'], branch_price_only=True,
        magnit_store_id=target, location={'address':store.address,'latitude':store.latitude,
                                          'longitude':store.longitude,'radius_m':100}))
    assert requested == selected
    assert [row.id for row in result.stores] == ([target] if selected else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(('reported','status','availability'), [
    ({'quantity':4},'availability_only','available'),
    ({'quantity':0},'availability_only','unavailable'),
    ({'quantity':4,'price':{'value':7500}},'availability_only','available'),
    ({'quantity':4,'price':7500,'promotion':'unexpected'},'availability_only','available'),
    ({'quantity':-4},'unconfirmed','unknown'),
    ({'quantity':4,'isMissing':True},'availability_only','unavailable'),
    ({'quantity':4,'name':None},'unconfirmed','unknown'),
    ({'quantity':4,'storeCode':'99999'},'unconfirmed','unknown'),
    ({'quantity':4,'name':'Сыр контрольный 250 г'},'identity_changed','unknown'),
])
async def test_magnit_stock_can_be_observed_without_fresh_price(reported,status,availability):
    old = saved_offer()
    async def exact(url,*,params):
        assert url=='https://magnit.ru/webgate/v2/goods/1010/stores/56123'
        assert params=={'storetype':'1','catalogtype':'1'}
        return {'storeCode':old.store.id,'id':old.id,'name':old.name,**reported}

    transport = SimpleNamespace(json=exact)
    engine = SimpleNamespace(transport=transport,search_lock=asyncio.Lock())
    result = await refresh(engine,[old],SearchRequest(query='Сыр'),magnit_independent_fields=True)
    row, = result['items']
    assert row['status']==status
    assert row['observation']['availability_observation']['state']==availability
    assert row['observation']['price_observation_fresh'] is False
    assert row['observation']['physical_stock_guaranteed'] is False
    assert row['observation']['price_observed_at']==old.observed_at
    if status=='availability_only':
        assert row['current']['stock_observed_at']!=old.observed_at
        assert row['current']['stock_evidence']=='magnit_branch_detail'
        assert row['current']['price_is_reference_only'] is True
        assert row['terms_changed'] is False
    assert await read_magnit(transport,old) is None


@pytest.mark.asyncio
async def test_magnit_valid_price_and_online_stock_have_independent_age_limits():
    old = saved_offer()
    expiry = datetime.now(timezone.utc)+timedelta(minutes=1)
    async def exact(url,*,params):
        return {'storeCode':old.store.id,'id':old.id,'name':old.name,'quantity':4,'price':7500,
                'promotion':{'oldPrice':11000,'endDate':expiry.isoformat()}}

    current = (await read_magnit(SimpleNamespace(json=exact),old,independent_fields=True)).model_dump()
    assert current['price_rub']==75
    assert current['price_valid_until']==expiry.isoformat()
    assert price_refresh_due_at(current)==expiry.timestamp()
    overview = observation(current,'refreshed',as_of=expiry+timedelta(seconds=5))
    assert overview['price_observation_fresh'] is False
    assert overview['availability_observation']['state']=='available'
    assert observation(current,'refreshed',as_of=expiry+timedelta(minutes=5))['availability_observation']['state']=='unknown'


def test_price_refresh_due_at_accounts_for_bundle_expiry_and_older_records():
    observed = datetime.now(timezone.utc)
    offer = {'observed_at':observed.isoformat()}
    assert price_refresh_due_at(offer)==(observed+timedelta(days=1)).timestamp()
    expired = observed-timedelta(minutes=1)
    offer['quantity_promotion']={'valid_until':expired.isoformat()}
    assert price_refresh_due_at(offer)==expired.timestamp()
    assert price_refresh_due_at({'observed_at':observed.date().isoformat()}) is None


@pytest.mark.asyncio
async def test_magnit_access_pause_stops_background_and_manual_exact_reads(tmp_path):
    old = saved_offer()
    requests = []
    async def exact(url,*,params):
        requests.append(url)
        response = httpx.Response(429,request=httpx.Request('GET',url),headers={'Retry-After':'3600'})
        response.raise_for_status()

    engine = SimpleNamespace(transport=SimpleNamespace(json=exact,runtime=tmp_path),search_lock=asyncio.Lock())
    request = SearchRequest(query='Сыр')
    before = datetime.now(timezone.utc).timestamp()
    denied = await refresh(engine,[old,old],request,magnit_independent_fields=True)
    assert len(requests)==1
    assert all(row['status']=='network_blocked' and row['current'] is None for row in denied['items'])
    assert magnit_retry_after(tmp_path)>=before+3600
    manual = await refresh(engine,[old],request)
    assert manual['items'][0]['status']=='network_blocked' and len(requests)==1
