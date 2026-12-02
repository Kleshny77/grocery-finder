import httpx
import pytest

from grocery.auchan_scanner import AuchanScanner, DIRECTORY, SCANNER, parse_scanner_product
from grocery.models import SearchRequest, Store


def detail():
    return dict(id=7,code='milk',gimaId='891415',mainEan='4690363226269',
        title='Молоко 3,2% 1 л',basketStep=1,isAdult=False,
        price={'value':999,'per':'item'},oldPrice={'value':1999},
        stock={'storeId':27,'qty':20},
        characteristics=[{'title':'Белки на 100 г, г','value':3}])


def scanner():
    return {'data':dict(ean='4690363226269',gima_id=891415,showcase_type='offline',
        is_online=True,product_type_id=1,price=99.99,discount=None)}


def test_scanner_uses_only_native_price_and_preserves_unknown_stock():
    store=Store(id='591',name='Ашан',address='Ивантеевская 25А',distance_m=2000)
    o=parse_scanner_product(scanner(),detail(),store,SearchRequest(query='молоко'),'now')
    assert o.price_rub==99.99 and o.regular_price_rub is None and not o.requires_loyalty
    assert o.store.id=='591' and o.store_context_verified and o.fulfillment=='pickup'
    assert o.stock is None and o.availability=='unknown' and o.gtin_verified
    assert o.unit_price==99.99 and o.unit_price_unit=='liter'
    assert o.nutrition.basis=='100g' and o.nutrition.fiber is None


@pytest.mark.parametrize('field,value',[
    ('ean','4640017350536'),('gima_id',71841),('showcase_type','online'),
    ('product_type_id',2),('price',0),('discount',{'discount_price':50})])
def test_scanner_rejects_wrong_identity_channel_and_unverified_terms(field,value):
    payload=scanner();payload['data'][field]=value
    assert parse_scanner_product(payload,detail(),Store(id='591',name='Ашан'),SearchRequest(query='молоко'),'now') is None


@pytest.mark.asyncio
async def test_scanner_reads_each_branch_without_customer_or_delivery_context():
    calls=[]
    class Client:
        async def get(self,url,**kw):
            if url==DIRECTORY:
                data=[dict(id=internal,external_id=str(ext),name='Ашан',address=address,
                    latitude=lat,longitude=lon) for internal,ext,address,lat,lon in [
                        (393,591,'Ивантеевская 25А',55.816811,37.735396),
                        (392,574,'Окружной 2А стр1',55.80398,37.744756)]]
            else:data=detail()
            return httpx.Response(200,json=data,request=httpx.Request('GET',url))
        async def post(self,url,**kw):
            if url==SCANNER:
                body=kw['json'];calls.append(body)
                assert set(body)=={'ean','merchant_id','is_employee'} and body['is_employee'] is False
                data=scanner();data['data']['price']=80 if body['merchant_id']==574 else 100
            else:
                assert url.endswith('/search')
                data={'items':[{'products':[{'code':'milk','gimaId':'891415'}]}]}
            return httpx.Response(200,json=data,request=httpx.Request('POST',url))
    class Transport:http=Client()
    result=await AuchanScanner(Transport()).search(SearchRequest(query='молоко'))
    assert {(o.store.id,o.price_rub) for o in result.offers}=={('574',80),('591',100)}
    assert len(calls)==2 and result.truncated and result.status=='partial'
    assert len(result.browser_evidence['branches'])==2
