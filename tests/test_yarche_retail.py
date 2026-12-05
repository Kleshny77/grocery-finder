import json
import pytest
from grocery.models import SearchRequest
from tests.retail_requests import retail_search_request
from grocery.yarche import YarcheRetail, SHOP, RETAILER, ADDRESS


class Reader(YarcheRetail):
    def __init__(self, wrong_shop=False, empty=False):
        self.wrong_shop,self.empty=wrong_shop,empty
        self.retailer=RETAILER
        self.branches=[dict(id='2789',shop_uuid=SHOP,address=ADDRESS,latitude=55.805712,longitude=37.755012)]

    async def get(self,path,params,req):
        if path.startswith('shops/'):
            return {'shopUuid':SHOP,'retailerUuid':RETAILER,'address':ADDRESS,
                    'lat':55.805712,'lon':37.755012}
        assert params['shopUuid']==SHOP and params['retailerUuid']==RETAILER
        return {'facet':{'request':json.dumps({'text':params['text'],'filters':{
            's_shop_uuid':['wrong' if self.wrong_shop else SHOP],'s_retailer_uuid':[RETAILER]}})},
            'total':0 if self.empty else 1,'items':[] if self.empty else [{
                'uuid':'b06d332d-e19e-5e67-b2c2-695314eab0bd','itemType':'offer','onlineRetailer':False,
                'partner':{'uuid':RETAILER},'title':'Макароны Феттучини, 500 г',
                'quantity':500,'quantityUnit':'г','priceData':{'new':{'type':'value','value':4998},'meta':{'currencyCode':'RUB'}}}]}


@pytest.mark.asyncio
async def test_local_promotion_enters_catalog_comparison_with_honest_scope():
    from grocery.ranking import rank
    req=retail_search_request(query='макароны',sources=['yarche'],mode='price')
    result=await Reader().search(req);offer,=result.offers
    assert (offer.source,offer.store.id,offer.sales_channel)==('yarche','2789','edadeal')
    assert offer.price_rub==49.98 and offer.unit_price==99.96
    assert offer.store_context_verified and offer.stock is None and offer.nutrition.basis=='unknown'
    assert len(rank(result.offers,req)['groups']['nearby_catalog'])==1


@pytest.mark.asyncio
async def test_response_from_other_branch_is_rejected():
    result=await Reader(wrong_shop=True).search(retail_search_request(query='макароны'))
    assert not result.offers and result.status=='error'
    assert result.browser_evidence['branches'][0]['state']=='unavailable'


@pytest.mark.asyncio
async def test_empty_promotions_do_not_claim_no_stock():
    result=await Reader(empty=True).search(retail_search_request(query='кола'))
    assert result.offers==[] and 'не означает, что товара нет' in result.message


@pytest.mark.asyncio
async def test_shop_outside_requested_radius_is_not_promoted():
    result=await Reader().search(SearchRequest(query='макароны',location={'radius_m':100}))
    assert result.status=='unsupported_region' and not result.offers


@pytest.mark.asyncio
async def test_blocked_native_reads_seven_separate_branch_catalogs():
    from types import SimpleNamespace
    from grocery.models import SourceResult
    provider=YarcheRetail(SimpleNamespace(http=None,locks={}))
    location = SearchRequest(query='макароны').location
    provider.branches = [
        {**branch, 'latitude':location.latitude, 'longitude':location.longitude}
        for branch in provider.branches
    ]
    async def blocked(req):return SourceResult(source='yarche',status='network_blocked',message='Captcha')
    provider.native=SimpleNamespace(search=blocked)
    seen=[]
    async def read(req,code,shop,address,**kwargs):
        seen.append((code,shop,address))
        return SourceResult(source='yarche',status='partial')
    provider.read_store_catalog=read
    result=await provider.search(SearchRequest(query='макароны',location={'radius_m':3000}))
    assert len(seen)==7 and len({x[1] for x in seen})==7
    assert result.browser_evidence['native_status']=='network_blocked'
    assert len(result.browser_evidence['branches'])==7
    assert all(b['sales_channel']=='edadeal' for b in result.browser_evidence['branches'])
