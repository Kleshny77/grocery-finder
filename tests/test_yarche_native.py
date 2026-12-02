import json
from types import SimpleNamespace
import httpx
import pytest
from grocery.budget import BudgetClient
from grocery.models import SearchRequest, now
from grocery.yarche_native import YarcheNative, SHOP_ADDRESS, selected_store, parse_product, category

CARD={'id':2789,'address':SHOP_ADDRESS,'location':[55.80590755900334,37.75618670740421],
      'city':{'id':550,'name':'Москва'}}


def row(**changes):
    return {'id':1,'shop_id':2789,'price':69.99,'discount_price':49.99,
        'discount_type':{'code':'percent','is_Nplus1':False},
        'product':{'name':'Творог 5% 180г','unit_code':'piece'},**changes}


def test_price_units_and_conditional_promotions():
    store=selected_store(CARD,SearchRequest(query='творог'))
    offer=parse_product(row(),store,now(),'milk')
    assert offer.price_rub==49.99 and offer.regular_price_rub==69.99 and offer.amount==180
    assert offer.unit_price==277.72 and offer.nutrition.basis=='unknown' and offer.stock is None
    assert parse_product(row(discount_type={'code':'Nplus1','is_Nplus1':True}),store,now(),'milk') is None
    assert parse_product(row(product={'name':'Творог','unit_code':'unknown'}),store,now(),'milk') is None
    with pytest.raises(ValueError):parse_product(row(shop_id=123),store,now(),'milk')


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [CARD, ""])
async def test_uses_only_standard_pages_and_reads_past_first_page(tmp_path,monkeypatch,selected):
    (tmp_path/'yarche-session.json').write_text('[]');seen=[]
    def respond(req):
        seen.append(req.url.path)
        if req.url.path=='/get_shops/550':return httpx.Response(200,json=[CARD])

        if req.url.path=='/get_shop/':return httpx.Response(200,json=selected)
        if req.url.path.endswith('/0/24/'):
            rows=[row(id=i+10,product={'name':'Кефир 1% 900г','unit_code':'piece'}) for i in range(24)]
        elif req.url.path.endswith('/24/24/'):rows=[row()]
        else:raise AssertionError(req.url.path)
        return httpx.Response(200,json={'total_count':25,'discounts':rows})
    monkeypatch.setattr('grocery.yarche_native.BudgetClient',
                        lambda **kw: BudgetClient(**kw, transport=httpx.MockTransport(respond)))
    result=await YarcheNative(SimpleNamespace(runtime=tmp_path,locks={})).search(SearchRequest(query='творог'))
    assert result.status=='partial' and len(result.offers)==1 and not result.truncated
    assert seen==['/get_shop/','/get_shops/550',
                 '/get_discounts/milk/day/2789/0/24/','/get_discounts/milk/day/2789/24/24/']


@pytest.mark.asyncio
async def test_discovers_every_nearby_branch_and_rejects_price_shop_mismatch(tmp_path,monkeypatch):
    (tmp_path/'yarche-session.json').write_text('[]')
    second={**CARD,'id':3082,'address':'Москва, Измайловский проезд, 5/1 к1','location':[55.796864,37.768791]}
    far={**CARD,'id':9999,'location':[55.6,37.76]}
    seen=[]
    def respond(req):
        seen.append(req.url.path)
        if req.url.path=='/get_shops/550':return httpx.Response(200,json=[CARD,second,far])
        if req.url.path.startswith('/set_shop/'):return httpx.Response(200,json={})
        # Wrong shop_id in price rows must never leak across branches.
        if req.url.path=='/get_shop/':return httpx.Response(200,json=CARD)
        if '/get_discounts/' in req.url.path:return httpx.Response(200,json={'total_count':1,'discounts':[row()]})
        raise AssertionError(req.url.path)
    monkeypatch.setattr('grocery.yarche_native.BudgetClient',
                        lambda **kw: BudgetClient(**kw, transport=httpx.MockTransport(respond)))
    req=SearchRequest(query='творог');req.location.radius_m=3000
    result=await YarcheNative(SimpleNamespace(runtime=tmp_path,locks={})).search(req)
    assert len(result.offers)==1 and result.offers[0].store.id=='2789'
    assert [b['state'] for b in result.browser_evidence['branches']]==['offers','unavailable']
    assert result.truncated and '/get_discounts/milk/day/3082/0/24/' in seen and not any('/9999/' in p for p in seen)


def test_categories_and_address_identity():
    assert category('кола')=='napitki' and category('Coca-Cola')=='napitki'
    assert category('шоколад')=='alldiscount' and category('творог')=='milk'
    with pytest.raises(ValueError):selected_store({**CARD,'id':2790},SearchRequest(query='творог'))
