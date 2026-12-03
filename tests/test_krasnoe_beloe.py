from grocery.krasnoe_beloe import offer_from_row
from grocery.models import Store, now
import asyncio
import pytest


def test_requires_disclosed_price_and_matching_shop_number():
    store=Store(id='3743488',name='К&Б',address='Амурская 1А к2',distance_m=97)
    row={'id':1,'name':'Молоко','amount':'0.9 л., Россия','url':'/catalog/milk/', 'price':74.99,'shopNum':'21126'}
    selected={'shopNum':'21126'}
    offer=offer_from_row(row,store,selected,now())
    assert offer.price_rub==74.99 and offer.amount==900 and offer.unit_price_unit=='liter'
    assert offer.store_context_verified and offer.stock is None
    assert offer_from_row({**row,'price':0},store,selected,now()) is None
    assert offer_from_row({**row,'shopNum':'other'},store,selected,now()) is None
    assert offer_from_row({**row,'price':None,'average_price':50},store,selected,now()) is None
    assert offer_from_row({**row,'shopNum':None},store,{},now()) is None


@pytest.mark.asyncio
async def test_timeout_keeps_prior_prices_and_does_not_reuse_late_branch_reply():
    from grocery.krasnoe_beloe import KrasnoeBeloe
    from grocery.models import SearchRequest
    request = SearchRequest(query='молоко')
    point = request.location
    class Reader(KrasnoeBeloe):
        def __init__(self):self.calls=[]
        async def read(self,command,timeout=20):
            self.calls.append(command)
            if command['action']=='stores':return {'shops':[
                dict(id=i,address='Дом '+str(i),lat=point.latitude,lng=point.longitude+i*.001) for i in [3,2,1]]}
            if command['shop_id']=='2':raise asyncio.TimeoutError
            assert command['shop_id']=='1'
            return dict(selected={'id':'1','address':'Дом 1','shopNum':'A'},products=[
                dict(id='sku',name='Молоко',amount='1 л',url='/catalog/milk/',price=80,shopNum='A')])
    reader=Reader();result=await reader.read_catalog(request)
    assert len(result.offers)==1 and result.offers[0].store.id=='1'
    assert [b['state'] for b in result.browser_evidence['branches']]==['offers','unavailable','not_checked']
    assert len(reader.calls)==3 and result.status=='partial'


@pytest.mark.asyncio
async def test_empty_price_service_response_is_not_an_empty_or_hidden_assortment():
    from grocery.krasnoe_beloe import KrasnoeBeloe
    from grocery.models import SearchRequest
    request = SearchRequest(query='молоко')
    point = request.location
    class Reader(KrasnoeBeloe):
        def __init__(self):self.calls=0
        async def read(self,command,timeout=20):
            if command['action']=='stores':return {'shops':[
                dict(id=i,address='Дом '+str(i),lat=point.latitude,lng=point.longitude+i*.001) for i in [1,2]]}
            self.calls+=1
            return dict(selected=dict(id='1',address='Дом 1',shopNum='A'),products=[],price_error='empty_product_data')
    reader=Reader();result=await reader.read_catalog(request)
    assert result.status=='error' and not result.offers and reader.calls==1
    assert [r['state'] for r in result.browser_evidence['branches']]==['unavailable','not_checked']
    assert result.browser_evidence['hidden_price_count']==0
