from copy import deepcopy

import pytest

from grocery.metro import Metro, delivery_context
from grocery.models import SearchRequest
from grocery.ranking import rank
from test_metro_yarche import Client


def context(**updates):
    req=SearchRequest(query='творог')
    return {'store_id':18,'receipt_type':'DELIVERY','order_type':'b2c','is_auth':False,
            'header_delivery':True,'header_address':'Москва, Амурская улица, 1Ак3',
            'address':'Москва, Амурская улица, 1Ак3','coordinates':[55.808306,37.760054],
            'logistic_finished':True,'logistic_code':'min_order','logistic_title':'Заказ от 2000 ₽',**updates}


def test_metro_delivery_requires_native_house_geo_type_and_service_readback():
    req=SearchRequest(query='творог')
    result=delivery_context(context(),req)
    assert result['store_id']=='18' and result['minimum_order_rub']==2000
    for patch in [{'address':'Москва, Амурская улица, 1Ак2'}, {'header_address':'Москва, Амурская улица, 1А'},
                  {'coordinates':[55.80,37.74]}, {'receipt_type':'PICKUP'}, {'order_type':'b2b'},
                  {'logistic_finished':False}, {'logistic_code':'unknown'}, {'header_delivery':False}]:
        assert delivery_context(context(**patch),req) is None


class Page:
    def __init__(self,changed=False):self.count=0;self.changed=changed
    async def wait_for_function(self,*args,**kwargs):pass
    async def evaluate(self,*args):
        self.count+=1
        return context(address='Москва, Амурская улица, 1Ак2') if self.changed and self.count>1 else context()


class Transport:
    browser_enabled=True
    def __init__(self,req,changed=False):self.http=Client(req,near=False);self.p=Page(changed)
    async def page(self,source):return self.p


@pytest.mark.asyncio
async def test_metro_home_delivery_uses_retained_native_tc_and_unknown_checkout_fee():
    req=SearchRequest(query='творог')
    result=await Metro(Transport(req)).search(req)
    o=result.offers[0]
    assert o.fulfillment=='delivery' and o.delivery_address_verified
    assert o.delivery_verified_address=='Москва, Амурская улица, 1Ак3'
    assert o.minimum_order_rub==2000 and o.delivery_fee_rub is None
    assert o.delivery_quote.quote_context=='service_conditions'
    ranked=rank(result.offers,req)
    assert ranked['preferred_group']=='delivery_confirmed'
    assert o.metrics['checkout_total_rub'] is None


@pytest.mark.asyncio
async def test_metro_address_change_during_search_downgrades_delivery():
    req=SearchRequest(query='творог')
    result=await Metro(Transport(req,changed=True)).search(req)
    o=result.offers[0]
    assert o.fulfillment=='delivery_candidate' and not o.delivery_address_verified
    assert o.delivery_quote is None and o.minimum_order_rub is None
    assert rank(result.offers,req)['preferred_group'] is None
