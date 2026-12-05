from copy import deepcopy

import httpx
import pytest

from grocery.auchan import Auchan, parse_nutrition, parse_product, parse_store
from grocery.models import SearchRequest, Store
from grocery.ranking import rank


def product():
    return {'id': 7, 'code': 'tvorog', 'title': 'Творог 200 г', 'active': True, 'basketStep': 1,
            'stock': {'storeId': 574, 'qty': 3, 'not_available': False,
                      'shops': [{'id': 161, 'applied': True, 'address_string': 'Москва, Окружной проезд 2А стр1'}]},
            'price': {'value': 100, 'currency': 'RUB', 'per': 'item'},
            'characteristics': [{'title': 'Белки на 100 г, г', 'value': 18}],
            'energy_value': {'calories': 90, 'proteins': 18}}


def test_auchan_distinguishes_directory_inventory_and_merchant_ids():
    req = SearchRequest(query='творог', location={'latitude':55.8, 'longitude':37.73})
    store = parse_store({'id':392,'external_id':'0574','name':'АШАН','address':'Москва',
                         'latitude':55.80398,'longitude':37.744756},req)
    assert store.id == '574'
    assert 1000 < store.distance_m < 1050
    offer = parse_product(product(), store, req, '2026-11-13T12:00:00Z')
    assert offer.unit_price == 500 and offer.store_context_verified
    assert not offer.delivery_address_verified
    assert rank([offer], req)['preferred_group'] is None
    wrong = product(); wrong['stock']['storeId'] = 161
    assert parse_product(wrong,store,req,'now') is None
    missing = product(); missing['stock']['shops'][0]['applied'] = False
    assert parse_product(missing,store,req,'now') is None


def test_auchan_explicit_nutrition_and_online_price_are_not_shelf_recommendation():
    p = product(); n = parse_nutrition(p)
    assert n.basis == '100g' and n.protein == 18 and n.kcal == 90 and n.fiber is None
    assert parse_nutrition({'energy_value':p['energy_value']}).basis == 'unknown'
    p['characteristics'].append({'title':'Жиры на 100 мл, г','value':2})
    assert parse_nutrition(p).basis == 'unknown'
    store = Store(id='574',name='Ашан',distance_m=500)
    p = product(); p['basketStep'] = 2
    assert parse_product(p,store,SearchRequest(query='творог'),'now') is None


@pytest.mark.asyncio
async def test_auchan_uses_complete_physical_directory_and_scopes_search():
    class Client:
        async def get(self,url,**kwargs):
            if url.endswith('/shops/external-list'):
                data=[{'id':392,'external_id':'574','name':'Ашан','address':'Москва',
                       'latitude':55.80398,'longitude':37.744756}]
            else:
                assert kwargs['params']['merchantId']=='574'
                data=deepcopy(product())
            return httpx.Response(200,json=data,request=httpx.Request('GET',url))
        async def post(self,url,**kwargs):
            assert kwargs['json']=={'query':'творог'}
            assert kwargs['params']['merchantId']=='574'
            return httpx.Response(200,json={'items':[{'products':[{'code':'tvorog'}]}]},request=httpx.Request('POST',url))
    class Transport:
        http=Client()
    result=await Auchan(Transport()).search(SearchRequest(query='творог',location={'radius_m':1000}))
    assert result.status=='partial' and len(result.offers)==1
    assert result.offers[0].fulfillment=='delivery_candidate'
    assert 'радиусе нет' in result.message
