import httpx,pytest
from types import SimpleNamespace
from grocery.coolclever import CoolClever,shop_model,verify_selection,parse_product
from grocery.models import SearchRequest,now

SHOP={'id':84,'fullAddress':'Москва, Маршала Рокоссовского, 8к2','coords':{'lat':55.811548,'lng':37.72679}}
ROW={'id':'curd','active':True,'name':'Творог 5% 500г','translit':'tvorog','dataPrice':{'price':249,'unit':1,'measure':'шт'}}

def selected(shop=SHOP):return {'success':True,'basket':{'tt':shop,'delivery':{'isDelivery':False}}}

def test_branch_context_and_price_units():
    s=shop_model(SHOP,SearchRequest(query='творог'));verify_selection(selected(),s)
    with pytest.raises(ValueError):verify_selection(selected({**SHOP,'id':85}),s)
    with pytest.raises(ValueError):verify_selection(selected({**SHOP,'fullAddress':'Другой дом'}),s)
    o=parse_product(ROW,s,now());assert o.unit_price==498 and o.amount==500 and o.stock is None
    assert parse_product({**ROW,'dataPrice':{'price':49.9,'unit':100,'measure':'г'}},s,now()) is None


def test_reviewed_storefront_in_radius_requires_unchanged_native_identity():
    raw={'id':6,'fullAddress':'Алтайская ул, 4, Москва','coords':{'lat':55.819701,'lng':37.803848}}
    req=SearchRequest(query='творог')
    store=shop_model(raw,req)
    assert store.distance_m < 3000
    verify_selection(selected(raw),store)
    for changed in [dict(raw,id=7),dict(raw,fullAddress='Алтайская ул, 4 корп. 2, Москва'),
                    dict(raw,coords={'lat':55.819701,'lng':37.8036})]:
        assert shop_model(changed,req).longitude == float(changed['coords']['lng'])
        with pytest.raises(ValueError):verify_selection(selected(changed),store)

@pytest.mark.asyncio
async def test_new_store_in_radius_and_failed_selector_are_visible(monkeypatch):
    second={**SHOP,'id':85,'fullAddress':'Москва, Другой дом','coords':{'lat':55.807,'lng':37.761}}
    original=httpx.AsyncClient;seen=[]
    def factory(**kw):
        state={}
        def respond(req):
            seen.append(req.url.path)
            if req.url.path.endswith('data/shops'):
                return httpx.Response(200,json={'success':True,'shops':[SHOP,second], 'pager':{'totalCount':2}})
            if req.url.path.endswith('basket/setup'):
                import json
                state['id']=json.loads(req.content)['shopId']
                # Always selects SHOP: second branch must not acquire its prices.
                return httpx.Response(200,json=selected())
            if req.url.path.endswith('basket'):return httpx.Response(200,json=selected())
            if req.url.path.endswith('catalog/search'):
                assert state['id']==84
                assert req.url.params['currentPage']=='1'
                return httpx.Response(200,json={'success':True,'result':{'products':[ROW]},'pager':{'totalPages':1,'currentPage':1}})
            raise AssertionError(req.url)
        return original(**kw,transport=httpx.MockTransport(respond))
    monkeypatch.setattr('grocery.coolclever.BudgetClient',factory)
    req=SearchRequest(query='творог');req.location.radius_m=3000
    r=await CoolClever(SimpleNamespace()).search(req)
    assert len(r.offers)==1 and r.offers[0].store.id=='84' and r.truncated
    assert {b['store_id']:b['state'] for b in r.browser_evidence['branches']}=={'84':'offers','85':'unavailable'}
