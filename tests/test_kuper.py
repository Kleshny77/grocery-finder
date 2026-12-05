import httpx
import pytest

from grocery.kuper import KuperAccess, STORES
from grocery.models import SearchRequest


@pytest.mark.asyncio
async def test_kuper_does_not_retry_known_user_captcha_or_open_login():
    class Page:
        async def evaluate(self,script):return {'challenge':True}
    class Client:
        async def get(self,*args,**kwargs):raise AssertionError('Do not repeat known CAPTCHA')
    class Transport:
        http=Client();pages={'kuper':Page()}
        async def page(self,*args,**kwargs):raise AssertionError('Do not launch login')
    r=await KuperAccess(Transport()).search(SearchRequest(query='творог'))
    assert r.status=='network_blocked' and r.read_method=='access_check'
    assert not r.offers and 'повторный вход' in r.message


@pytest.mark.asyncio
@pytest.mark.parametrize('status,text',[(403,'Forbidden'),(200,'Разверните картинку горизонтально'),(429,'Too many requests')])
async def test_kuper_blocked_http_never_becomes_login_or_catalog(status,text):
    class Client:
        async def get(self,url,**kwargs):
            assert url==STORES
            assert kwargs['params']['shipping_method']=='delivery'
            return httpx.Response(status,text=text,request=httpx.Request('GET',url))
    class Transport:http=Client();pages={}
    r=await KuperAccess(Transport()).search(SearchRequest(query='творог'))
    assert r.status=='network_blocked' and r.read_method=='access_check' and not r.offers


@pytest.mark.asyncio
async def test_kuper_accessible_locator_is_not_a_connected_product_catalog():
    request = SearchRequest(query='творог')
    class Client:
        async def get(self,url,**kwargs):
            return httpx.Response(200,json={'stores':[{'id':123,'name':'Магазин','vertical':'grocery',
                'location':{'lat':request.location.latitude,'lon':request.location.longitude}}]},
                request=httpx.Request('GET',url))
    class Transport:http=Client();pages={}
    r=await KuperAccess(Transport()).search(request)
    assert r.status=='partial' and r.read_method=='access_check' and not r.offers
    assert r.error_code=='catalog_context_unverified'
    assert r.browser_evidence['locator']['grocery_nearby']==1
    assert r.browser_evidence['branches'][0]['state']=='not_checked'
