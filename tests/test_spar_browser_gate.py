import httpx
import pytest

from grocery.models import SearchRequest
from grocery.ranking import rank
from grocery.spar import Spar


class Client:
    async def get(self,url,**kwargs):
        if 'shops_json' in url:
            data={'ITEMS':[{'ID':'42','XML_ID':'1554','ACTIVE':'Y','PROPS':{'COORDS':'55.80,37.74','ADDRESS':'Москва, Богородский Вал6'}}]}
        else:
            assert kwargs['params']['location']=='1554'
            data={'products':[{'id':'7','vendorCode':'123','name':'Творог 200 г','price':'100 ₽',
                 'url':'https://myspar.ru/catalog/test/','location':{'id':['1554']},'unit':{'name':'шт','min':1}}],'total':1}
        return httpx.Response(200,json=data,request=httpx.Request('GET',url))


class Page:
    async def wait_for_selector(self,*args,**kwargs):pass
    async def evaluate(self,script,*args):
        if not args:return {'shop_code':'1554'}
        return {'article':'123','shop_code':'1554','price':'100 ₽','unit':'шт','observed_at':'2026-11-13T12:00:00Z',
                'nutrition_title':'На100г','rows':[{'label':'Белки, г','value':'18'}]}


class Transport:
    browser_enabled=True
    def __init__(self,path,page=None):self.http=Client();self.runtime=path;self.pages={'spar':page}if page else{};self.launches=0
    async def page(self,source):self.launches+=1;return Page()


@pytest.mark.asyncio
async def test_first_public_spar_search_never_opens_chrome(tmp_path):
    t=Transport(tmp_path);req=SearchRequest(query='творог')
    r=await Spar(t).search(req)
    assert t.launches==0 and len(r.offers)==1
    assert r.offers[0].nutrition.basis=='unknown' and not r.offers[0].store_context_verified
    assert not r.offers[0].delivery_address_verified and rank(r.offers,req)['preferred_group'] is None


@pytest.mark.asyncio
async def test_spar_reuses_existing_page_without_new_window(tmp_path):
    t=Transport(tmp_path,page=Page())
    r=await Spar(t).search(SearchRequest(query='творог'))
    assert t.launches==0 and r.offers[0].nutrition.protein==18
    assert not r.offers[0].delivery_address_verified


@pytest.mark.asyncio
async def test_explicit_login_marker_allows_profile_reuse_but_never_proves_delivery(tmp_path):
    (tmp_path/'login-requested-spar').touch()
    t=Transport(tmp_path);req=SearchRequest(query='творог')
    r=await Spar(t).search(req)
    assert t.launches==1 and len(r.offers)==1
    assert r.offers[0].availability=='unknown' and not r.offers[0].delivery_address_verified
    assert rank(r.offers,req)['preferred_group'] is None
