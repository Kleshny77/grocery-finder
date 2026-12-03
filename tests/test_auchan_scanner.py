import httpx
import pytest

from grocery.auchan_scanner import AuchanScanner, DIRECTORY, SCANNER, parse_scanner_product
from grocery.budget import BudgetExceeded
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


async def search_outcomes(outcomes, *, candidate_rows=None, reported_count=None):
    calls = []
    rows = candidate_rows if candidate_rows is not None else [
        {'code': f'milk-{i}', 'gimaId': str(891415+i)} for i in range(len(outcomes))]

    class Client:
        async def get(self, url, **kw):
            calls.append(('GET', url))
            if url == DIRECTORY:
                data = [dict(external_id='591', name='Ашан', address='Ивантеевская 25А',
                             latitude=55.816811, longitude=37.735396, store_format='Супермаркет')]
            else:
                i = int(kw['params']['code'].split('-')[-1])
                assert kw['params']['merchantId'] == '591'
                data = dict(detail(), code=rows[i]['code'], gimaId=rows[i]['gimaId'],
                            mainEan=str(4690363226269+i))
                if outcomes[i] == 'detail_store':
                    data['stock'] = {'storeId':574}
                if outcomes[i] == 'detail_ean':
                    data['mainEan'] = None
                if outcomes[i] == 'weight':
                    data['price'] = {'per':'kg', 'value':999}
            return httpx.Response(200, json=data, request=httpx.Request('GET', url))

        async def post(self, url, **kw):
            calls.append(('POST', url))
            status = 200
            if url == SCANNER:
                i = kw['json']['ean'] - 4690363226269
                assert kw['json']['merchant_id'] == 591 and kw['json']['is_employee'] is False
                outcome = outcomes[i]
                if outcome == 'budget':
                    raise BudgetExceeded('bounded fixture')
                data = scanner()
                data['data'].update(ean=str(4690363226269+i), gima_id=891415+i)
                if outcome == '404':
                    status = 404
                elif outcome == 'discount':
                    data['data']['discount'] = {'discount_price':50}
                elif outcome == 'scanner_ean':
                    data['data']['ean'] = '4640017350536'
                elif outcome == 'scanner_identity':
                    data['data']['gima_id'] = 1
                elif outcome == 'channel':
                    data['data']['showcase_type'] = 'online'
                elif outcome == 'price':
                    data['data']['price'] = None
                elif outcome == '500':
                    status = 500
            else:
                assert url.endswith('/search') and kw['params']['merchantId'] == '591'
                data = {'products_counter': len(rows) if reported_count is None else reported_count,
                        'items': [{'products': rows}]}
            return httpx.Response(status, json=data, request=httpx.Request('POST', url))

    class Transport:
        http = Client()

    req = SearchRequest(query='молоко', per_source_limit=20,
        location={'latitude':55.816811, 'longitude':37.735396, 'radius_m':100})
    return await AuchanScanner(Transport()).search(req), calls


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome,reason,state', [
    ('404', 'scanner_ean_not_found', 'prices_unverified'),
    ('discount', 'discount_terms_unverified', 'prices_unverified'),
    ('scanner_ean', 'scanner_ean_mismatch', 'prices_unverified'),
    ('scanner_identity', 'scanner_identity_mismatch', 'prices_unverified'),
    ('channel', 'scanner_channel_unverified', 'prices_unverified'),
    ('price', 'scanner_price_missing', 'prices_unverified'),
    ('weight', 'price_unit_unverified', 'prices_unverified'),
    ('detail_store', 'detail_store_context_mismatch', 'unavailable'),
    ('detail_ean', 'detail_ean_unverified', 'unavailable'),
    ('budget', 'request_budget', 'not_checked'),
    ('500', 'scanner_read_failed', 'unavailable'),
])
async def test_candidates_without_accepted_prices_keep_reason_and_unknown_assortment(outcome, reason, state):
    result, calls = await search_outcomes([outcome])
    branch, = result.browser_evidence['branches']
    assert result.offers == [] and result.status == 'partial' and result.truncated
    assert branch['state'] == state and branch['state'] != 'no_matches'
    assert branch['sales_channel'] == 'auchan_store_scanner'
    assert branch['search_window']['unique_candidate_skus'] == 1
    assert branch['price_failures'] == {reason:1}
    assert branch['unknown_eans'] == (1 if outcome == '404' else 0)
    assert len(calls) <= 4
    if outcome == 'budget':
        assert branch['stop_reason'] == 'request_budget'


@pytest.mark.asyncio
async def test_only_empty_search_is_no_matches_and_does_not_read_eans():
    result, calls = await search_outcomes([])
    branch, = result.browser_evidence['branches']
    assert branch['state'] == 'no_matches' and branch['price_failures'] == {}
    assert branch['search_window']['unique_candidate_skus'] == 0
    assert result.offers == [] and branch['scanner_responses'] == 0
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('rows,total,reason', [
    ([{'code':'milk-without-identity'}], 1, 'candidate_identity_unverified'),
    ([], 2, 'candidate_rows_missing'),
])
async def test_unusable_search_candidates_do_not_become_empty_search(rows, total, reason):
    result, calls = await search_outcomes([], candidate_rows=rows, reported_count=total)
    branch, = result.browser_evidence['branches']
    assert branch['state'] == 'prices_unverified' and branch['price_failures'] == {reason:1}
    assert result.offers == [] and len(calls) == 2


@pytest.mark.asyncio
async def test_working_price_survives_unknown_discount_and_budget_reasons():
    result, _ = await search_outcomes(['ok', '404', 'discount', 'budget'])
    branch, = result.browser_evidence['branches']
    offer, = result.offers
    assert offer.price_rub == 99.99 and offer.sales_channel == 'auchan_store_scanner'
    assert offer.stock is None and offer.availability == 'unknown'
    assert branch['state'] == 'offers' and branch['stop_reason'] == 'request_budget'
    assert branch['price_failures'] == {
        'scanner_ean_not_found':1, 'discount_terms_unverified':1, 'request_budget':1}


@pytest.mark.asyncio
async def test_failure_accounting_keeps_twelve_candidate_cap():
    result, calls = await search_outcomes(['discount'] * 13)
    branch, = result.browser_evidence['branches']
    assert result.offers == [] and branch['state'] == 'prices_unverified'
    assert branch['search_window']['unique_candidate_skus'] == 13
    assert branch['scanner_responses'] == 12
    assert branch['price_failures'] == {'discount_terms_unverified':12}
    assert len(calls) == 2 + 12 * 2
