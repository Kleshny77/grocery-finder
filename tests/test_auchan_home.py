from copy import deepcopy

import httpx
import pytest

from grocery.auchan import Auchan, parse_delivery_router, parse_geocoder
from grocery.models import SearchRequest
from grocery.ranking import rank
from test_auchan import product


REQUEST = SearchRequest(query='творог', catalog_only=False, location={
    'address':'Москва, Тестовая улица, 1Ак3', 'latitude':55.812345, 'longitude':37.761111,
})


def geocoder(house='1Ак3'):
    return {'data':{'success':True,'need_house':False,'suggests':[{'is_full':True,'region_id':1,
      'address':{'address_string':'Москва, Тестовая улица, '+house,'house':house,
                 'geo_lat':'55.812345','geo_lon':'37.761111'}}]}}


def router(mid=27):
    return {'data':{'delivery_available':True,'region_id':1,'delivery':{'merchant_id':mid,'is_default':True,
      'cost_min':1,'cost_free':3500,'delivery_starts_at':'2026-11-14T12:00:00+03:00'}}}


def test_auchan_native_house_and_service_router_are_required_together():
    req=REQUEST
    geo=parse_geocoder(geocoder(),req)
    assert geo and geo['address'].endswith('1Ак3')
    assert parse_geocoder(geocoder('1Ак2'),req) is None
    scope=parse_delivery_router(router(),geo)
    assert scope['store_id']=='27' and scope['free_delivery_from_rub']==3500
    assert '12:00' in scope['eta_text'] and 'МСК' in scope['eta_text']
    assert 'minimum_order_rub' not in scope and 'delivery_fee_rub' not in scope
    wrong=router();wrong['data']['delivery_available']=False
    assert parse_delivery_router(wrong,geo) is None
    wrong=router();wrong['data']['region_id']=2
    assert parse_delivery_router(wrong,geo) is None


class Client:
    def __init__(self,changed=False,wrong_product=False):self.routes=0;self.changed=changed;self.wrong_product=wrong_product
    async def get(self,url,**kwargs):
        if url.endswith('/shops/external-list'):
            data=[{'external_id':'574','name':'АШАН Черкизовская','address':'Москва, Окружной проезд 2А стр1','latitude':55.80398,'longitude':37.744756},
                  {'external_id':'27','name':'АШАН Лефортово','address':'Москва, шоссе Энтузиастов12к2','latitude':55.74762,'longitude':37.70844}]
        else:
            assert kwargs['params']['merchantId']=='27'
            data=deepcopy(product());data['stock']['storeId']=574 if self.wrong_product else 27
            data['stock']['shops']=[{'id':26,'name':'Лефортово','applied':True,'address_string':'Москва, шоссе Энтузиастов12к2'}]
        return httpx.Response(200,json=data,request=httpx.Request('GET',url))
    async def post(self,url,**kwargs):
        if '/address-suggest-geocode/' in url:
            assert isinstance(kwargs['json']['geo_lat'],str)
            data=geocoder()
        elif '/delivery-methods-for-address/' in url:
            assert kwargs['json']['geo_lat']=='55.812345'
            self.routes+=1;data=router(574 if self.changed and self.routes>1 else 27)
        else:
            assert kwargs['params']['merchantId']=='27'
            data={'items':[{'products':[{'code':'tvorog'}]}]}
        return httpx.Response(200,json=data,request=httpx.Request('POST',url))


class Transport:
    def __init__(self,**kwargs):self.http=Client(**kwargs)


@pytest.mark.asyncio
async def test_auchan_uses_delivery_merchant27_instead_of_nearest574_and_no_fake_fee():
    req=REQUEST
    result=await Auchan(Transport()).search(req)
    o=result.offers[0]
    assert o.store.id=='27' and o.fulfillment=='delivery' and o.delivery_address_verified
    assert o.delivery_fee_rub is None and o.minimum_order_rub is None
    assert o.delivery_quote.free_delivery_from_rub==3500
    assert rank(result.offers,req)['preferred_group']=='delivery_confirmed'
    assert o.metrics['checkout_total_rub'] is None


@pytest.mark.asyncio
async def test_auchan_wrong_merchant_detail_or_changed_router_cannot_win():
    req=REQUEST
    wrong=await Auchan(Transport(wrong_product=True)).search(req)
    assert not wrong.offers
    changed=await Auchan(Transport(changed=True)).search(req)
    o=changed.offers[0]
    assert not o.delivery_address_verified and o.delivery_quote is None
    assert rank(changed.offers,req)['preferred_group'] is None
