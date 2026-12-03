from copy import deepcopy

import httpx
import pytest

from grocery.budget import Budget, current_budget
from grocery.models import SearchRequest
from grocery.providers import Globus
from grocery.ranking import rank


ADDRESS = 'Москва, Тестовая улица, 1А корпус 3'


def request():
    return SearchRequest(query='творог', location={'address':ADDRESS,'latitude':55.8,'longitude':37.76,'radius_m':1000})


class Transport:
    def __init__(self,address=True,account=False,changed=False):
        self.address, self.account, self.changed = address, account, changed
        self.patches, self.app_ids = [], set()
        self.context_reads, self.searches = 0, 0
        self.context = {}

    async def json(self,url,method='GET',headers=None,json=None,**kwargs):
        from grocery.budget import consume
        consume()
        self.app_ids.add(headers['X-App-Id'])
        assert not any(k.lower()=='authorization' for k in headers)
        if url.endswith('directories/stores'):
            return {'data':{'stores':[{'id':5024,'name':'Глобус Косино','full_addr':'Москва, Новоухтомское шоссе2А',
                    'location':{'latitude':55.713106,'longitude':37.844738},'is_delivery_available':False}]}}
        if url.endswith('directories/map-polygons'):
            return {'data':{'map_polygons':[]},'notifications':[{'code':'not_delivery_zone','message':'Адрес не входит в зону доставки'}]}
        if url.endswith('context'):
            if method=='PATCH':
                self.patches.append(deepcopy(json))
                self.context = deepcopy(json['context'])
                if json['context']['purchase_method']==2:
                    assert json['context']['address']['house']=='1Ак3'
                    assert json['context']['address']['apartment']==''
                return {'data':{}}
            self.context_reads+=1
            if self.context_reads==1 and not self.account:
                response=httpx.Response(404,request=httpx.Request('GET',url))
                raise httpx.HTTPStatusError('new anonymous device',request=response.request,response=response)
            store_id = 5555 if self.searches and self.changed else self.context.get('store_id', 5024)
            return {'data':{'context':{'purchase_method':self.context.get('purchase_method',2),
              'store_id':store_id,'user_uuid':'ACCOUNT_FIXTURE'if self.account else None,
              'is_default':False,'im_available':False,'address':{'full_addr':'Москва, Тестовая улица, 1Ак3',
              'geo_lat':55.8,'geo_long':37.76}if self.address else None}}}
        if url.endswith('catalog/search:result'):
            self.searches += 1
            return {'data':{'products':{'items':[{'id':123,'name_required':'Творог 200 г','price':10000,'active':True,'url':'/products/123/'}]}}}
        raise AssertionError(url)


@pytest.mark.asyncio
async def test_globus_explicit_outside_zone_is_only_stated_after_home_readback():
    req=request()
    t=Transport();result=await Globus(t).search(req)
    assert 'Адрес не входит в зону доставки' in result.message
    assert 'собственная доставка' in result.offers[0].warnings[0].casefold()
    assert result.offers[0].fulfillment=='catalog' and not result.offers[0].delivery_address_verified
    assert result.offers[0].store_context_verified
    assert result.browser_evidence['branches'][0]['verified_store_id'] == '5024'
    assert rank(result.offers,req)['preferred_group'] is None
    assert [p['context']['purchase_method'] for p in t.patches]==[2,1]
    assert len(t.app_ids)==1


@pytest.mark.asyncio
async def test_globus_null_address_cannot_confirm_a_home_or_delivery_rejection():
    req=request()
    result=await Globus(Transport(address=False)).search(req)
    assert 'Адрес не входит в зону доставки' not in result.message
    assert 'не подтверждено' in result.message
    assert not result.offers[0].delivery_address_verified
    assert rank(result.offers,req)['preferred_group'] is None


@pytest.mark.asyncio
async def test_globus_never_updates_an_unexpected_authenticated_context():
    t=Transport(account=True)
    req=request()
    req.location.address += ', кв.42'
    result=await Globus(t).search(req)
    assert result.status=='error' and not result.offers and t.patches==[]


def test_globus_checker_rejects_wrong_house_coordinates_or_store_and_address_free_text():
    req=request()
    c={'data':{'context':{'purchase_method':2,'store_id':5024,'user_uuid':None,'is_default':False,'im_available':False,
       'address':{'full_addr':'Москва, Амурская улица, 1Ак2','geo_lat':55.808306,'geo_long':37.760054}}}}
    zone={'notifications':[{'code':'not_delivery_zone'}]}
    assert Globus.rejected_home(c,zone,req,{'5024'}) is False
    req.location.address='Москва, Амурская улица, 1Ак3, кв.42'
    assert Globus.anonymous_address(req) is None


@pytest.mark.asyncio
async def test_globus_discards_prices_when_the_selected_store_changes_after_the_read():
    result = await Globus(Transport(changed=True)).search(request())
    assert result.status == 'error' and result.offers == []
    assert result.error_code == 'store_catalog_unverified'
    assert result.browser_evidence['branches'][0]['state'] == 'unavailable'


@pytest.mark.asyncio
async def test_globus_reserves_the_store_readback_under_a_small_budget():
    t = Transport()
    token = current_budget.set(Budget(6))
    try:
        result = await Globus(t).search(request())
    finally:
        current_budget.reset(token)
    assert len(result.offers) == 1 and result.offers[0].store_context_verified
    assert t.context_reads == 3 and t.searches == 1
    assert [patch['context']['purchase_method'] for patch in t.patches] == [1]
