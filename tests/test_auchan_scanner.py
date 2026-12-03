import httpx
import pytest

from grocery.auchan_scanner import AuchanScanner, DIRECTORY, SCANNER, parse_scanner_product
from grocery.models import SearchRequest, Store


def detail():
    return dict(id=7,code='milk',gimaId='891415',mainEan='4690363226269',
        title='Молоко 3,2% 1 л',basketStep=1,isAdult=False,
        price={'value':999,'per':'item'},oldPrice={'value':1999},
        stock={'storeId':591,'qty':20},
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
@pytest.mark.parametrize('wrong_detail_context', [False, True])
async def test_scanner_reads_each_branch_without_customer_or_delivery_context(wrong_detail_context):
    calls=[]
    searches=[]
    products = {'574': ('milk', '891415', '4690363226269'),
                '591': ('another-milk', '71841', '4640017350536')}
    class Client:
        async def get(self,url,**kw):
            if url==DIRECTORY:
                data=[dict(id=internal,external_id=str(ext),name='Ашан',address=address,
                    latitude=lat,longitude=lon,store_format='Супермаркет') for internal,ext,address,lat,lon in [
                        (393,591,'Ивантеевская 25А',55.816811,37.735396),
                        (392,574,'Окружной 2А стр1',55.80398,37.744756)]]
            else:
                merchant = kw['params']['merchantId']
                code, gima, barcode = products[merchant]
                assert kw['params']['code'] == code
                data = dict(detail(), code=code, gimaId=gima, mainEan=barcode,
                            stock={'storeId': 574 if wrong_detail_context else int(merchant)})
            return httpx.Response(200,json=data,request=httpx.Request('GET',url))
        async def post(self,url,**kw):
            if url==SCANNER:
                body=kw['json'];calls.append(body)
                assert set(body)=={'ean','merchant_id','is_employee'} and body['is_employee'] is False
                _, gima, barcode = products[str(body['merchant_id'])]
                assert body['ean'] == int(barcode)
                data=scanner();data['data'].update(gima_id=int(gima),ean=barcode,price=80 if body['merchant_id']==574 else 100)
            else:
                assert url.endswith('/search')
                merchant = kw['params']['merchantId']
                searches.append(merchant)
                code, gima, _ = products[merchant]
                row = {'code':code,'gimaId':gima,'categoryCodes':['milk']}
                data={'products_counter':2,'items':[{'products':[row, row]}]}
            return httpx.Response(200,json=data,request=httpx.Request('POST',url))
    class Transport:http=Client()
    req = SearchRequest(query='молоко', location={'latitude':55.807, 'longitude':37.74, 'radius_m':3000})
    result=await AuchanScanner(Transport()).search(req)
    assert set(searches) == {'574','591'}
    expected = {('574','891415',80)}
    if not wrong_detail_context:
        expected.add(('591','71841',100))
    assert {(o.store.id,o.catalog_product_id,o.price_rub) for o in result.offers} == expected
    assert len(calls)==len(expected) and result.truncated and result.status=='partial'
    branches = {row['store_id']: row for row in result.browser_evidence['branches']}
    assert branches['591']['state'] == ('unavailable' if wrong_detail_context else 'offers')
    assert branches['574']['store_format'] == 'Супермаркет'
    assert branches['574']['search_window'] == {'source_reported_count':2, 'unique_candidate_skus':1,
                                              'category_candidate_counts':{'milk':1}}
