from copy import deepcopy

import httpx
import pytest

from grocery.models import SearchRequest
from grocery.ranking import rank
from grocery.spar import Spar
from grocery.spar_session import READ_PRODUCT_STATE, READ_SELECTED_RECIPIENT


HOME='Москва, Тестовая улица, 1Ак3'
URL='https://myspar.ru/catalog/tvorog/tvorog-test/'


def request():
    return SearchRequest(query='творог', location={'address':HOME,'latitude':55.808306,'longitude':37.760054})


def context(shop='1554',address=HOME,observed='2026-11-13T12:00:00Z'):
    return {'auth_required':False,'widget_present':True,'selection_verified':True,'delivery_type':'delivery',
            'shop_code':shop,'address':address,'latitude':55.808306,'longitude':37.760054,'observed_at':observed}


class Client:
    def __init__(self,scope='1554'):self.scope=scope
    async def get(self,url,**kwargs):
        if 'shops_json' in url:
            data={'ITEMS':[{'ID':'42','XML_ID':'1554','ACTIVE':'Y','PROPS':{'COORDS':'55.80,37.74','ADDRESS':'Москва, Богородский Вал6'}}]}
        else:
            assert kwargs['params']['location']==self.scope
            data={'products':[{'id':'7','vendorCode':'123','name':'Творог 200 г','price':'100 ₽','url':URL,
                               'location':{'id':[self.scope]},'unit':{'name':'шт','min':1}}],'total':1}
        return httpx.Response(200,json=data,request=httpx.Request('GET',url))


class Page:
    url=URL
    def __init__(self,after=None,shop='1554',price='90 ₽'):
        self.context_reads=0;self.after=after;self.shop=shop;self.price=price;self.product_reads=0
    async def wait_for_selector(self,*args,**kwargs):pass
    async def evaluate(self,script,*args):
        if script==READ_SELECTED_RECIPIENT:
            self.context_reads+=1
            return deepcopy(self.after) if self.after and self.context_reads>1 else context(self.shop)
        if script==READ_PRODUCT_STATE:
            self.product_reads+=1
            return {'article':'123','shop_code':self.shop,'price':self.price,'unit':'шт','read_kind':'hydrated_page',
                    'login_required':False,'button_present':True,'button_enabled':True,'other_shop_price':False,
                    'nutrition_title':'На100г','rows':[{'label':'Белки, г','value':'18'}],
                    'observed_at':'2026-11-13T12:00:01Z'}
        return {'shop_code':self.shop}
    async def goto(self,*args,**kwargs):raise AssertionError('Do not navigate away from user form')


class Transport:
    browser_enabled=True
    def __init__(self,page):self.http=Client(page.shop);self.pages={'spar':page};self.launches=0
    async def page(self,*args,**kwargs):raise AssertionError('Existing page must be reused')


@pytest.mark.asyncio
async def test_spar_reads_native_recipient_before_after_and_does_not_infer_stock_from_button():
    req=request()
    page=Page(after=context(observed='2026-11-13T12:00:02Z'))
    r=await Spar(Transport(page)).search(req);o=r.offers[0]
    assert page.context_reads==2 and page.product_reads==1
    assert o.delivery_address_verified and o.delivery_verified_address==HOME
    assert o.price_rub==90 and o.store.id=='1554' and o.store_context_verified
    assert o.fulfillment=='delivery_candidate' and o.availability=='unknown' and o.stock is None
    assert rank(r.offers,req)['preferred_group'] == 'address_catalog'
    assert rank(r.offers,req.model_copy(update={'catalog_only':False}))['preferred_group'] is None
    assert r.read_method=='native_browser' and r.status=='partial'


@pytest.mark.asyncio
async def test_spar_changed_recipient_clears_home_and_price_context():
    page=Page(after=context(address='Москва, Тестовая улица, 1Ак2'))
    req=request()
    r=await Spar(Transport(page)).search(req);o=r.offers[0]
    assert not o.delivery_address_verified and o.delivery_verified_address is None and not o.store_context_verified
    assert 'изменился' in r.message and rank(r.offers,req)['preferred_group'] is None


@pytest.mark.asyncio
async def test_spar_delivery_warehouse_absent_from_map_never_becomes_nearest_store():
    page=Page(shop='9999')
    r=await Spar(Transport(page)).search(request());o=r.offers[0]
    assert o.store.id=='9999' and o.store.address is None and o.store.distance_m is None
    assert o.delivery_address_verified and o.availability=='unknown'


@pytest.mark.asyncio
async def test_spar_incomplete_native_price_retains_scoped_catalog_candidate():
    page=Page(price=None)
    r=await Spar(Transport(page)).search(request());o=r.offers[0]
    assert o.price_rub==100 and not o.store_context_verified and o.availability=='unknown'
    assert any('поискового индекса' in warning for warning in o.warnings)
