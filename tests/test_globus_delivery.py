from copy import deepcopy
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from grocery.budget import Budget, current_budget
from grocery.models import SearchRequest
from grocery.offer_state import availability_observation, catalog_availability_observation, observation
from grocery.providers import Globus
from grocery.ranking import rank

ADDRESS = 'Москва, Тестовая улица, 1А корпус 3'


def request():
    return SearchRequest(query='творог', per_source_limit=10,
                         location={'address':ADDRESS,'latitude':55.8,'longitude':37.76,'radius_m':1000})


class Transport:
    def __init__(self,address=True,account=False,changed=False,products=None):
        self.address, self.account, self.changed = address, account, changed
        self.patches, self.app_ids = [], set()
        self.context_reads, self.searches = 0, 0
        self.context = {}
        self.products = products

    async def json(self,url,method='GET',headers=None,json=None,**kwargs):
        from grocery.budget import consume
        consume()
        self.app_ids.add(headers['X-App-Id'])
        assert not any(k.lower()=='authorization' for k in headers)
        if url.endswith('directories/stores'):
            return {'data':{'stores':[{'id':5024,'name':'Глобус Косино','full_addr':'Москва, Новоухтомское шоссе2А',
                    'location':{'latitude':55.713106,'longitude':37.844738},'is_delivery_available':False}]}}
        if url.endswith('directories/map-polygons'):
            return {'data':{'map_polygons':[]},'notifications':[{'code':'not_delivery_zone','message':'Адрес не входит в зону доставки'}]}
        if url.endswith('context'):
            if method=='PATCH':
                self.patches.append(deepcopy(json))
                self.context = deepcopy(json['context'])
                if json['context']['purchase_method']==2:
                    assert json['context']['address']['house']=='1Ак3'
                    assert json['context']['address']['apartment']==''
                return {'data':{}}
            self.context_reads+=1
            if self.context_reads==1 and not self.account:
                response=httpx.Response(404,request=httpx.Request('GET',url))
                raise httpx.HTTPStatusError('new anonymous device',request=response.request,response=response)
            store_id = 5555 if self.searches and self.changed else self.context.get('store_id', 5024)
            return {'data':{'context':{'purchase_method':self.context.get('purchase_method',2),
              'store_id':store_id,'user_uuid':'ACCOUNT_FIXTURE'if self.account else None,
              'is_default':False,'im_available':False,'address':{'full_addr':'Москва, Тестовая улица, 1Ак3',
              'geo_lat':55.8,'geo_long':37.76}if self.address else None}}}
        if url.endswith('catalog/search:result'):
            self.searches += 1
            if self.products is not None:
                assert json == {'query':'творог','sort':'price_asc','include':['products'],
                                'pagination':{'per_page':10,'page':1}}
                return {'data':{'products':{'items':deepcopy(self.products),
                                           'pagination':{'page':1,'per_page':10,'total':len(self.products)}}}}
            return {'data':{'products':{'items':[{'id':123,'name_required':'Творог 200 г','price':10000,'active':True,'url':'/products/123/'}]}}}
        raise AssertionError(url)


@pytest.mark.asyncio
async def test_globus_explicit_outside_zone_is_only_stated_after_home_readback():
    req=request()
    t=Transport();result=await Globus(t).search(req)
    assert 'Адрес не входит в зону доставки' in result.message
    assert 'собственная доставка' in result.offers[0].warnings[0].casefold()
    assert result.offers[0].fulfillment=='catalog' and not result.offers[0].delivery_address_verified
    assert result.offers[0].store_context_verified
    assert result.browser_evidence['branches'][0]['verified_store_id'] == '5024'
    assert rank(result.offers,req)['preferred_group'] is None
    assert [p['context']['purchase_method'] for p in t.patches]==[2,1]
    assert len(t.app_ids)==1


@pytest.mark.asyncio
async def test_globus_null_address_cannot_confirm_a_home_or_delivery_rejection():
    req=request()
    result=await Globus(Transport(address=False)).search(req)
    assert 'Адрес не входит в зону доставки' not in result.message
    assert 'не подтверждено' in result.message
    assert not result.offers[0].delivery_address_verified
    assert rank(result.offers,req)['preferred_group'] is None


@pytest.mark.asyncio
async def test_globus_never_updates_an_unexpected_authenticated_context():
    t=Transport(account=True)
    req=request()
    req.location.address += ', кв.42'
    result=await Globus(t).search(req)
    assert result.status=='error' and not result.offers and t.patches==[]


def test_globus_checker_rejects_wrong_house_coordinates_or_store_and_address_free_text():
    req=request()
    c={'data':{'context':{'purchase_method':2,'store_id':5024,'user_uuid':None,'is_default':False,'im_available':False,
       'address':{'full_addr':'Москва, Амурская улица, 1Ак2','geo_lat':55.808306,'geo_long':37.760054}}}}
    zone={'notifications':[{'code':'not_delivery_zone'}]}
    assert Globus.rejected_home(c,zone,req,{'5024'}) is False
    req.location.address='Москва, Амурская улица, 1Ак3, кв.42'
    assert Globus.anonymous_address(req) is None


@pytest.mark.asyncio
async def test_globus_discards_prices_when_the_selected_store_changes_after_the_read():
    result = await Globus(Transport(changed=True)).search(request())
    assert result.status == 'error' and result.offers == []
    assert result.error_code == 'store_catalog_unverified'
    assert result.browser_evidence['branches'][0]['state'] == 'unavailable'


@pytest.mark.asyncio
async def test_globus_reserves_the_store_readback_under_a_small_budget():
    t = Transport()
    token = current_budget.set(Budget(6))
    try:
        result = await Globus(t).search(request())
    finally:
        current_budget.reset(token)
    assert len(result.offers) == 1 and result.offers[0].store_context_verified
    assert t.context_reads == 3 and t.searches == 1
    assert [patch['context']['purchase_method'] for patch in t.patches] == [1]


def card_product():
    return {
        'id':'000000000000743914_ST','name_optional':'Какао-напиток растворимый Хрутка,',
        'name_required':'480г','price':36999,'order_price':36999,'cost':38999,
        'package_type':'piece','unit_basket_text':'шт','unit_price_text':'1 шт',
        'basket_min_volume':1,'basket_step':1,'active':True,
        'promotions':[{'type':1,'action_is_applied':False}],
        'price_representation':{'style':'special','main_value':36999,'additional_value':38999,
                                'comments':['без карты'],'chips_text':None},
        'preview_image':{'url':'https://image.globus.ru/mobile/63/91/5016391.jpg','with_safe_area':True},
        'url':'/products/kakao-napitok-rastvorimyj-xrutka-480g-743914_ST/',
    }


def test_globus_package_prices_use_kopeks_and_explicit_no_card_label():
    row=card_product()
    assert Globus.package_display_price(row)==36999
    assert Globus.explicit_no_card(row['price_representation']) is True
    assert Globus.ordinary_display_price(row,Globus.package_display_price(row))==38999


@pytest.mark.parametrize('changes',[
    {'package_type':'weight'}, {'unit_basket_text':'кг'}, {'unit_price_text':'100 г'},
    {'basket_min_volume':2}, {'basket_step':0.5}, {'basket_step':True},
    {'price':'36999'}, {'price':0}, {'price':True}, {'order_price':37000},
])
def test_globus_package_display_price_rejects_non_single_package_amounts(changes):
    row=card_product();row.update(changes)
    assert Globus.package_display_price(row) is None
    assert Globus.ordinary_display_price(row,Globus.package_display_price(row)) is None


def test_globus_package_display_price_requires_matching_displayed_amount():
    row=card_product();row['price_representation']['main_value']=37000
    assert Globus.package_display_price(row) is None


def test_globus_unconditional_package_price_does_not_need_a_card():
    row=card_product();row.update(promotions=[],cost=None)
    row['price_representation'].update(style='regular',additional_value=None,comments=[])
    assert Globus.ordinary_display_price(row,Globus.package_display_price(row))==36999


@pytest.mark.parametrize('display',[
    None, {}, {'style':'special','comments':[]},
    {'style':'special+regular_crossed','comments':['без карты']},
    {'style':'special','comments':['без карты','от 2 шт']},
])
def test_globus_explicit_no_card_requires_the_published_unambiguous_style(display):
    assert Globus.explicit_no_card(display) is False


@pytest.mark.parametrize('extra,cost,chips',[
    (None,38999,None), (38999,None,None), (38999,39000,None),
    (38999.0,38999,None), (True,38999,None), (0,0,None),
    (36999,36999,None), (38999,38999,'от 2 шт'),
])
def test_globus_ordinary_price_rejects_unconfirmed_secondary_amount(extra,cost,chips):
    row=card_product();row['cost']=cost
    row['price_representation'].update(additional_value=extra,chips_text=chips)
    assert Globus.ordinary_display_price(row,Globus.package_display_price(row)) is None


@pytest.mark.parametrize('allow_loyalty,expected_price,condition,regular',[
    (False,389.99,'Без карты',None),
    (True,369.99,'По карте',389.99),
])
@pytest.mark.asyncio
async def test_globus_read_store_selects_requested_card_terms_and_keeps_photo_metadata(
        allow_loyalty,expected_price,condition,regular):
    row=card_product();transport=Transport(products=[row,row])
    req=request().model_copy(update={'allow_loyalty':allow_loyalty})
    result=await Globus(transport).search(req)
    assert len(result.offers)==1
    offer=result.offers[0]
    assert offer.price_rub==expected_price
    assert offer.requires_loyalty is allow_loyalty
    assert offer.price_condition==condition
    assert offer.regular_price_rub==regular
    assert offer.price_basis=='package' and offer.amount==480 and offer.amount_unit=='g'
    assert offer.unit_price==round(expected_price/0.48,2)
    assert offer.store.id=='5024' and offer.store_context_verified
    assert offer.price_context_method=='globus_guest_store_readback'
    photo=offer.metrics['product_photo']
    assert photo=={'source':'globus','sku':row['id'],'name':offer.name,
                   'images':[row['preview_image']['url']],'observed_at':offer.observed_at,
                   'status':'exact_package'}
    assert 'sha256' not in photo and 'checked_at' not in photo
    assert transport.searches==1
    branch=result.browser_evidence['branches'][0]
    assert branch['verified_store_id']=='5024' and branch['search_rows']==2
    assert branch['search_total']==2


@pytest.mark.parametrize('allow_loyalty',[False,True])
@pytest.mark.parametrize('extra,cost,chips',[
    (None,38999,None),(38999,None,None),(38999,39000,None),(38999,38999,'от 2 шт'),
])
@pytest.mark.asyncio
async def test_globus_read_store_never_falls_back_to_card_price_when_extra_is_unverified(
        allow_loyalty,extra,cost,chips):
    row=card_product();row['cost']=cost
    row['price_representation'].update(additional_value=extra,chips_text=chips)
    req=request().model_copy(update={'allow_loyalty':allow_loyalty})
    result=await Globus(Transport(products=[row])).search(req)
    assert result.offers==[]
    assert result.browser_evidence['branches'][0]['verified_store_id']=='5024'
    assert result.browser_evidence['branches'][0]['search_rows']==1


def test_globus_product_image_accepts_only_the_published_official_host():
    row=card_product()
    assert Globus.product_image(row)==row['preview_image']['url']


@pytest.mark.parametrize('preview',[
    None, 'https://image.globus.ru/mobile/63/91/5016391.jpg', {},
    {'url':'http://image.globus.ru/mobile/63/91/5016391.jpg'},
    {'url':'https://image.globus.ru.example.org/mobile/63/91/5016391.jpg'},
    {'url':'https://user:password@image.globus.ru/mobile/63/91/5016391.jpg'},
    {'url':'https://image.globus.ru:444/mobile/63/91/5016391.jpg'},
    {'url':'https://[malformed/image.jpg'},
])
def test_globus_product_image_rejects_unbound_or_unsafe_previews(preview):
    assert Globus.product_image({'preview_image':preview}) is None


@pytest.mark.asyncio
async def test_globus_invalid_photo_does_not_erase_the_verified_ordinary_price():
    row=card_product();row['preview_image']={'url':'https://unrelated.example/image.jpg'}
    result=await Globus(Transport(products=[row])).search(request())
    assert len(result.offers)==1 and result.offers[0].price_rub==389.99
    assert 'product_photo' not in result.offers[0].metrics


@pytest.mark.asyncio
@pytest.mark.parametrize("state_id,active,expected",[
    (1, True, "available"), (2, False, "temporarily_unavailable"), (4, None, "unavailable"),
    (4, True, None), (1, False, None), (True, True, None), ("1", True, None),
])
async def test_storefront_signal_is_bound_to_sku_and_branch_without_confirming_shelf(state_id,active,expected):
    row=card_product()
    row.update(state_id=state_id, active=active, quantity=0, quantity_max=99)
    offer, = (await Globus(Transport(products=[row])).search(request())).offers
    offer.store = offer.store.model_copy(update={"distance_m":1})
    offer.fulfillment = "pickup"
    payload=offer.model_dump()
    status=catalog_availability_observation(payload)
    assert offer.stock is None and offer.stock_observed_at is None and offer.availability == "unknown"
    assert availability_observation(payload)["state"] == "unknown"
    if expected is None:
        assert status is None
        return
    assert status["state"] == expected and status["fresh"] and status["physical_stock_verified"] is False
    assert catalog_availability_observation(payload | {"store_context_verified":False}) is None
    assert catalog_availability_observation(payload | {"catalog_product_id":"different-SKU"}) is None
    modified = payload | {"store":payload["store"] | {"id":"5102"}}
    assert catalog_availability_observation(modified) is None
    assert observation(payload)["price_fresh"]
    assert not observation(payload, "network_blocked")["catalog_availability"]["fresh"]
    future = datetime.now(timezone.utc) + timedelta(minutes=6)
    assert not catalog_availability_observation(payload,as_of=future)["fresh"]
    req = request().model_copy(update={"query":"какао","catalog_only":False,"verified_only":False})
    ranked=rank([offer],req)
    if expected == "available":
        visible, = ranked["groups"]["nearby_unconfirmed"]
        assert visible.metrics["catalog_availability"]["state"] == expected
        assert visible.metrics["store_prices"][0]["catalog_availability"]["store_id"] == "5024"
    else:
        assert ranked["matched_offers"] == 0


@pytest.mark.parametrize('style,comments',[
    ('special',['по акции']), ('special+regular_crossed',['без карты']),
    ('unrecognized',['без карты']),
])
@pytest.mark.parametrize('allow_loyalty',[False,True])
@pytest.mark.asyncio
async def test_globus_undocumented_extra_price_stays_reference_only_and_cannot_win(
        style,comments,allow_loyalty):
    row=card_product();row['price_representation'].update(style=style,comments=comments)
    req=request().model_copy(update={'allow_loyalty':allow_loyalty})
    result=await Globus(Transport(products=[row])).search(req)
    assert len(result.offers)==1
    offer=result.offers[0]
    assert offer.price_is_reference_only is True
    # Put the mocked store inside the radius so the exclusion really checks
    # conditional pricing rather than the fixture's remote location.
    nearby=offer.model_copy(deep=True)
    nearby.store=offer.store.model_copy(update={'distance_m':1})
    nearby.fulfillment='pickup'
    assert rank([nearby],req)['preferred_group'] is None
