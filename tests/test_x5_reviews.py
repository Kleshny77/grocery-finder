from types import SimpleNamespace
import httpx
import pytest
from grocery.models import Offer
from grocery.retailer_reviews import x5_reviews,x5_result


def offer(source='perekrestok'):
    return Offer(id='branch:4331301',catalog_product_id='4331301',source=source,
                 name='Творог Молочный Знак 180г',price_rub=69.99,amount=180,amount_unit='g')


def count(pid='4331301',texts=1287):
    return {'content':{'plu_id':pid,'reviews_count':texts,'rating':4.89,'rating_count':1963}}


def test_exact_plu_texts_separate_votes_and_omit_private_fields():
    row={'plu_id':'4331301','rate':5,'text':'<b>Вкусный</b>', 'date':'2026-11-03T16:20:04Z','author':'private','id':'private'}
    r=x5_result(offer(),count(),{'items':[row,dict(row,plu_id='4331302'),dict(row,rate=12,date=None)],'has_next_page':True})
    assert r['rating_count']==1963 and r['review_count']==1287
    assert len(r['reviews'])==2 and r['excluded_other_product_rows']==1
    assert 'private' not in str(r) and r['reviews'][0]['text']=='Вкусный'
    assert r['reviews'][1]['rating'] is None and r['reviews'][1]['published_at'] is None
    assert r['sample_latest_date']=='2026-11-03'
    assert not r['reviews_period_complete'] and not r['store_specific']
    assert x5_result(offer(),count('other'),{})['status']=='variant_not_verified'


@pytest.mark.asyncio
@pytest.mark.parametrize('source,tenant,cap',[('perekrestok','TCX','tsx'),('pyaterochka','TC5','ts5')])
async def test_both_networks_send_tenant_capabilities_and_read_texts(source,tenant,cap):
    calls=[]
    def handler(req):
        calls.append(req)
        assert req.headers['x-tenant-id']==tenant
        assert f'tenant={cap};' in req.headers['x-capabilities']
        assert req.method=='GET' and req.url.params['plu_id']=='4331301'
        if req.url.path.endswith('/count'):return httpx.Response(200,json=count())
        assert dict(req.url.params)=={'plu_id':'4331301','page':'1','page_size':'20','sort':'useful'}
        return httpx.Response(200,json={'items':[{'plu_id':'4331301','text':'Нормально','rate':4}],'has_next_page':False})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r=await x5_reviews(SimpleNamespace(http=c),offer(source))
    assert r['status']=='reviews_observed' and len(calls)==2 and r['source']==source


@pytest.mark.asyncio
async def test_zero_texts_is_not_blocked_and_does_not_fetch_an_empty_page():
    calls=[]
    def handler(req):
        calls.append(req);return httpx.Response(200,json=count(texts=0))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r=await x5_reviews(SimpleNamespace(http=c),offer('pyaterochka'))
    assert len(calls)==1 and r['status']=='rating_observed' and r['reviews']==[] and r['review_count']==0


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[{'sales_channel':'edadeal'},{'catalog_product_id':'../other'},{'catalog_product_id':'１２３'}])
async def test_untrusted_identity_never_requests(change):
    o=offer().model_copy(update=change)
    assert (await x5_reviews(SimpleNamespace(),o))['status']=='not_supported'


@pytest.mark.asyncio
async def test_http_error_is_not_an_empty_review_sample():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(403))) as c:
        assert (await x5_reviews(SimpleNamespace(http=c),offer()))['status']=='unavailable'
