from types import SimpleNamespace
import pytest

from grocery.bristol import Bristol, BristolPromotions, exact_price
from grocery.budget import BudgetExceeded
from grocery.models import SearchRequest
from grocery.promotion_scan import PromotionScanRequest


def test_hidden_upper_bound_and_personal_discount_are_not_package_price():
    assert exact_price({'prices':{'type':'one_price_yellow_to','price_to':77}}) is None
    assert exact_price({'prices':{'type':'promo_one_price_yellow','promo_price':74.99,'regular_price':74.99,'dco_price':49}}) == 74.99
    assert exact_price({'prices':{'type':'two_prices_yellow','promo_price':89.99,'regular_price':119.99}}) == 89.99
    assert exact_price({'prices':{'type':'unknown','dco_price':49}}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('card_id,count', [('branch-a',1),('branch-b',0)])
async def test_search_requires_official_branch_card_and_rejects_candy(card_id,count):
    provider = Bristol(SimpleNamespace())
    calls=[]
    async def api(path,**params):
        calls.append((path,params))
        if path.endswith('/by_square'):
            return {'shops':[{'id':661,'number':'branch-a','name':'Щёлковское шоссе, 4','lat':55.803702,
                             'lon':37.759713,'store_status':'opened','community_id':12}]}
        if path.endswith('/shops/661'):return {'shop':{'number':card_id}}
        assert params['shop_number']=='branch-a' and params['products_without_shop'] is False
        return {'promo_products':[{'id':1,'name':'Напиток Кола 1,5л','prices':{'regular_price':75}},
                                  {'id':2,'name':'Конфеты со вкусом колы 200г','prices':{'regular_price':25}}]}
    provider.api=api
    result=await provider.read_catalog(SearchRequest(query='кола'))
    assert len(result.offers)==count
    if count:
        offer=result.offers[0]
        assert offer.unit_price==50 and offer.unit_price_unit=='liter'
        assert offer.store_context_verified and offer.stock is None
    else:
        assert len(calls)==2


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['end', 'overlapping_page', 'request_budget'])
async def test_next_page_keeps_branch_scope_and_retains_prices(reason):
    provider = Bristol(SimpleNamespace())
    pages = []
    async def api(path, **params):
        if path.endswith('/by_square'):
            return {'shops':[{'id':661,'number':'branch-a','name':'Щёлковское шоссе, 4',
                'lat':55.803702,'lon':37.759713,'store_status':'opened','community_id':12}]}
        if path.endswith('/shops/661'):
            return {'shop':{'number':'branch-a'}}
        assert params['shop_number'] == 'branch-a' and params['count'] == 24
        pages.append(params['page'])
        if params['page'] == 2 and reason == 'request_budget':
            raise BudgetExceeded('catalog request limit')
        first = params['page'] == 1 or reason == 'overlapping_page'
        ids = range(24) if first else range(24, 26)
        return {'products_count':26, 'promo_products':[
            {'id':i, 'name':f'Напиток Кола {i} 1л', 'prices':{'regular_price':75}}
            for i in ids]}
    provider.api = api
    result = await provider.read_catalog(SearchRequest(query='кола'))
    assert pages == [1, 2]
    assert len(result.offers) == (26 if reason == 'end' else 24)
    assert len({o.id for o in result.offers}) == len(result.offers)
    branch = result.browser_evidence['branches'][0]
    assert branch['search_complete'] is (reason == 'end')
    assert branch['stop_reason'] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize('mismatch', [False, True])
async def test_promotion_feeds_are_branch_scoped_and_read_food_and_household_without_query(mismatch):
    provider = BristolPromotions(SimpleNamespace())
    calls = []
    async def api(path, **params):
        if path.endswith('/by_square'):
            return {'shops':[{'id':661,'number':'branch-a','name':'Щёлковское шоссе, 4',
                'lat':55.803702,'lon':37.759713,'store_status':'opened','community_id':12}]}
        if path.endswith('/shops/661'):
            return {'shop':{'number':'branch-a'}}
        if path.endswith('/categories'):
            return {'promo_categories':[{'id':1,'name':'Продукты и напитки'},
                {'id':2,'name':'Промтовары'}, {'id':3,'name':'Крепкие напитки'}]}
        assert params['shop_number'] == 'branch-a' and params['promo'] is True
        assert 'query' not in params
        category, page = params['category_id'], params['page']
        calls.append((category, page))
        ids = range(24) if category == 1 and page == 1 else range(24,26) if category == 1 else [100]
        return {'category_name': 'Другая категория' if mismatch and page == 2 else
            'Продукты и напитки' if category == 1 else 'Промтовары',
            'promo_products':[{'id':i,'name':f'Продукт {i}', 'prices':{'regular_price':100,'promo_price':45,
                'type':'two_prices_yellow'}} for i in ids]}
    provider.api = api
    result = await provider.read_catalog(PromotionScanRequest(source='bristol', max_pages=3))
    assert len(result.offers) == (24 if mismatch else 27)
    scan = result.browser_evidence['branches'][0]['scan']
    assert scan['complete'] is (not mismatch)
    assert (3, 1) not in calls
    if not mismatch:
        assert calls == [(1,1),(1,2),(2,1)]
        assert scan['payable_offers'] == 27
        assert all(o.store.id == 'branch-a' and o.price_rub == 45 for o in result.offers)


def test_promotion_resume_requires_native_page_boundary():
    with pytest.raises(ValueError, match='кратно 24'):
        PromotionScanRequest(source='bristol', store_ids=['branch-a'], page_offset=80)
