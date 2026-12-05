from copy import deepcopy

import httpx
import pytest

from grocery.models import SearchRequest, Store
from grocery.monetka import Monetka, parse_product as monetka_product
from grocery.okey import Okey
from grocery.ranking import rank
from grocery.spar import parse_nutrition, parse_product as spar_product, parse_store


def test_spar_search_index_does_not_prove_stock_or_delivery():
    req=SearchRequest(query='творог')
    store=Store(id='1508',name='SPAR',address='Москва, Таллинская18',distance_m=500)
    p={'id':'7','vendorCode':'123','name':'Творог 200 г','price':'100 ₽','url':'https://myspar.ru/catalog/test/',
       'location':{'id':['1508']},'unit':{'name':'шт','min':1}}
    d={'article':'123','shop_code':'1508','price':'90.50 ₽','unit':'шт','observed_at':'2026-11-13T12:00:00Z',
       'nutrition_title':'Энергетическая ценность на 100 г','rows':[{'label':'Энергия, ккал','value':'90'},{'label':'Белки, г','value':'18'}]}
    o=spar_product(p,d,store,req,'now')
    assert o.price_rub==90.5 and o.unit_price==452.5
    assert o.store_context_verified and o.availability=='unknown' and not o.delivery_address_verified
    assert o.nutrition.basis=='100g' and o.nutrition.protein==18 and o.nutrition.fiber is None
    assert rank([o],req)['preferred_group'] is None
    wrong=deepcopy(d);wrong['shop_code']='1554'
    assert spar_product(p,wrong,store,req,'now').price_rub==100
    p['location']['id']=['1554']
    assert spar_product(p,d,store,req,'now') is None
    assert parse_nutrition({'rows':d['rows']}).basis=='unknown'


def test_spar_store_directory_id_and_weight_basis():
    req=SearchRequest(query='творог')
    s=parse_store({'ID':'161','XML_ID':'1554','ACTIVE':'Y','PROPS':{'COORDS':'55.80,37.74','ADDRESS':'Москва'}},req)
    assert s.id=='1554'
    p={'id':'7','name':'Творог развесной','price':'90 ₽','location':{'id':['1554']},'unit':{'name':'100 г'}}
    o=spar_product(p,{},s,req,'2026-11-13T12:00:00Z')
    assert o.price_basis=='kg' and o.unit_price==900


def test_monetka_requires_actual_mm_hub_inventory_id_and_kopecks():
    req=SearchRequest(query='творог')
    store=Store(id='2824',name='Монетка',distance_m=500)
    p={'id':12,'storeId':2824,'name':'Творог 200 г','prices':{'price':10000},'count':4}
    o=monetka_product(p,store,req,'now')
    assert o.price_rub==100 and o.unit_price==500
    assert not o.delivery_address_verified and rank([o],req)['preferred_group'] is None
    p['storeId']=202899
    assert monetka_product(p,store,req,'now') is None


@pytest.mark.asyncio
async def test_monetka_filters_other_brands_and_keeps_empty_catalog_partial():
    class Client:
        async def get(self,url,**kwargs):
            if url.endswith('/v1/stores'):
                data={'stores':[{'id':202899,'type':'MM','lat':55.75,'long':37.79},
                                {'id':298,'type':'HM','lat':55.808,'long':37.760}]}
            elif url.endswith('/nearest/hub'):
                data={'hubs':[{'id':2824,'aliasId':202899,'shopType':'MM','address':'Москва'},
                              {'id':80,'aliasId':298,'shopType':'HM','address':'Лента'}]}
            else:
                assert kwargs['params']['stores']=='2824'
                assert kwargs['params']['retailBrand']=='mntk'
                data={'items':[],'total':0}
            return httpx.Response(200,json=data,request=httpx.Request('GET',url))
    class Transport:http=Client()
    r=await Monetka(Transport()).search(SearchRequest(query='творог'))
    assert r.status=='partial' and not r.offers and r.stores[0].id=='2824'
    assert r.read_method=='access_check' and r.error_code=='empty_mm_hub_feed'
    assert r.browser_evidence['locator']['physical_mm_count']==1
    assert r.browser_evidence['selection_scope']=='out_of_radius_reference'
    assert r.browser_evidence['branches'][0]['state']=='empty_feed'
    assert 'не означает' in r.message and r.status!='unsupported_region'


@pytest.mark.asyncio
async def test_okey_migration_does_not_duplicate_lenta_stock():
    class Client:
        async def get(self,url,**kwargs):
            return httpx.Response(200,request=httpx.Request('GET','https://lenta.com/?web_platform=okey_web'))
    class Transport:http=Client()
    r=await Okey(Transport()).search(SearchRequest(query='творог'))
    assert r.status=='disabled' and not r.offers and 'Лент' in r.message


def test_monetka_weighted_type_never_implies_price_per_kg():
    req=SearchRequest(query='яблоки')
    store=Store(id='2824',name='Монетка')
    base={'id':12,'storeId':2824,'name':'Яблоки, весовые','prices':{'price':3999},'count':4}
    assert monetka_product({**base,'isWeight':True},store,req,'now') is None
    assert monetka_product({**base,'features':{'isWeight':True}},store,req,'now') is None
