import pytest

from grocery.models import Offer, QuantityPromotion, SearchRequest, SourceResult, Store
from grocery.ranking import rank


def offer(code, distance, **extra):
    return Offer(id='1', source='lenta', name='Йогурт 150г', amount=150, amount_unit='g',
                 price_rub=30, regular_price_rub=60, store=Store(id=code, name='Лента',
                 address='Москва, ' + code, distance_m=distance), fulfillment='pickup',
                 store_context_verified=True, **extra)


def test_discount_diversity_does_not_invent_savings_or_include_unverified_prices():
    rows = [offer('far', 2000), offer('near', 200), offer('card', 100, requires_loyalty=True)]
    rows += [rows[0].model_copy(update={'id':'2','name':'Йогурт 200г','amount':200,'price_rub':40,'regular_price_rub':100}),
             rows[0].model_copy(update={'id':'3','regular_price_rub':None}),
             rows[0].model_copy(update={'id':'4','regular_price_rub':20}),
             rows[0].model_copy(update={'id':'5','store_context_verified':False,'price_rub':1})]
    result=rank(rows, SearchRequest(query='йогурт', limit=2, mode='price'))
    deals=result['discount_offers']
    assert len(deals)==2 and result['distinct_discount_count']==2
    assert deals[0]['id']=='2' and deals[0]['discount_percent']==60 and deals[0]['saving_rub']==60
    assert deals[1]['store']['id']=='near'
    assert {s['id'] for s in deals[1]['same_price_stores']}=={'near','far'}


def test_quantity_offer_is_separate_until_requested_quantity_is_sufficient():
    product=offer('near',200).model_copy(update={'price_rub':100,'regular_price_rub':None,
        'quantity_promotion':QuantityPromotion(price_rub=75,minimum_quantity=2,condition='от 2 шт')})
    one=rank([product],SearchRequest(query='йогурт',mode='price',quantity=1))
    assert one['winners']['price']['kg'].price_rub==100
    assert not one['discount_offers']
    assert one['conditional_discount_offers'][0]['minimum_purchase_rub']==150
    two=rank([product],SearchRequest(query='йогурт',mode='price',quantity=2))
    winner=two['winners']['price']['kg']
    assert winner.price_rub==75 and winner.applied_min_quantity==2
    assert winner.metrics['goods_total_rub']==150
    assert two['discount_offers'][0]['discount_percent']==25
    assert not two['conditional_discount_offers']
    assert product.price_rub==100 and product.applied_min_quantity is None
    assert rank([product],SearchRequest(query='йогурт',quantity=1))['winners']['price']['kg'].price_rub==100


def test_quantity_offer_cannot_silently_enable_a_loyalty_price():
    product=offer('near',200).model_copy(update={'regular_price_rub':None,
        'quantity_promotion':QuantityPromotion(price_rub=20,minimum_quantity=2,condition='от 2 шт',requires_loyalty=True)})
    result=rank([product],SearchRequest(query='йогурт',quantity=2))
    assert result['winners']['price']['kg'].price_rub==30
    assert not result['discount_offers'] and result['conditional_discount_count']==1


def test_checkout_keeps_domshim_single_and_rastishka_bundle_separate():
    from grocery.discounts import checkout_prices
    sauce={'price_rub':79.99,'quantity_promotion':{'price_rub':69.99,'minimum_quantity':2,
          'condition':'от 2 шт','requires_loyalty':False}}
    single=checkout_prices(sauce,1)
    assert single['best_unit_rub']==69.99 and single['total_rub']==79.99
    assert single['conditional']['minimum_total_rub']==139.98
    assert single['actual_discount_percent'] is None
    assert checkout_prices(sauce,2)['total_rub']==139.98
    cocktail={'price_rub':34.99,'regular_price_rub':69.98,'applied_min_quantity':4,'requires_loyalty':True}
    assert checkout_prices(cocktail,1)['total_rub'] is None
    assert checkout_prices(cocktail,4)['total_rub']==139.96
    assert checkout_prices(cocktail,5)['total_rub'] is None


def test_discount_list_prefers_lower_price_and_keeps_other_sources_visible():
    rows=[offer('expensive',50).model_copy(update={'price_rub':40,'regular_price_rub':100}),
          offer('cheap',300), offer('cheap2',400),
          offer('other',100).model_copy(update={'source':'other','price_rub':50,'regular_price_rub':55})]
    result=rank(rows,SearchRequest(query='йогурт',limit=1))
    best=result['discount_offers'][0]
    assert result['distinct_discount_count']==2 and best['price_rub']==30
    assert {s['id'] for s in best['same_price_stores']}=={'cheap','cheap2'}
    assert result['discount_offers_by_source']['other'][0]['price_rub']==50


@pytest.mark.asyncio
async def test_cached_catalog_can_change_quantity_without_reusing_a_discounted_base(tmp_path, monkeypatch):
    from grocery import engine as module
    monkeypatch.setattr(module,'SOURCE_CATALOG',[{'id':'sample','name':'Sample','implemented':True,
                                                 'catalog_implemented':True,'access_mode':'api'}])
    class Fixed:
        calls=0
        async def search(self,request):
            self.calls+=1
            o=offer('near',100).model_copy(update={'source':'sample','price_rub':100,'regular_price_rub':None,
                'quantity_promotion':QuantityPromotion(price_rub=75,minimum_quantity=2,condition='от 2 шт')})
            return SourceResult(source='sample',status='ok',offers=[o])
    engine=module.Engine(tmp_path);provider=Fixed();engine.providers={'sample':provider}
    try:
        one=await engine.search(SearchRequest(query='йогурт',sources=['sample']))
        two=await engine.search(SearchRequest(query='йогурт',sources=['sample'],quantity=2,refresh=False))
        again=await engine.search(SearchRequest(query='йогурт',sources=['sample'],quantity=1,refresh=False))
        assert one['winners']['price']['kg']['price_rub']==again['winners']['price']['kg']['price_rub']==100
        assert two['winners']['price']['kg']['price_rub']==75 and two['quantity']==2
        assert not two['allow_loyalty'] and provider.calls==1
    finally:
        await engine.transport.close()


@pytest.mark.parametrize('badge,conditional', [
    ({'text':'2 + 2 по карте'}, True),
    ({'description':'Цена при покупке 4 шт.'}, True),
    ({'markdownDescription':'Получите четыре товара по цене двух'}, True),
    ({'text':'+15% с Магнит Пэй'}, False),
    ({'text':'По карте'}, False),
])
def test_magnit_single_pack_price_respects_multibuy_badges(badge, conditional):
    from grocery.live_product import parse_branch
    from grocery.magnit_scan import active_promotion
    store = Store(id='773579', name='Магнит')
    raw = dict(id='1000320907', storeCode=store.id, name='Растишка 210мл',
               price=3499, quantity=12, promotion=dict(isPromotion=True, oldPrice=6998),
               badges=[badge])
    result = parse_branch(raw, raw['id'], store, '1')
    assert active_promotion(raw) is not conditional
    if conditional:
        assert result['status'] == 'quantity_required' and result['offer'] is None
    else:
        assert result['offer']['price_rub'] == 34.99


@pytest.mark.parametrize('paid,free,ordinary,advertised,bundle,count_word', [
    (1, 1, 5998, 2999, 59.98, 'два'),
    (2, 1, 7499, 4999, 149.98, 'три'),
    (2, 2, 6998, 3499, 139.96, 'четыре'),
])
def test_magnit_verified_bundle_preserves_single_total_and_terms(paid,free,ordinary,advertised,bundle,count_word):
    from datetime import datetime, timedelta, timezone
    from grocery.discounts import checkout_prices
    from grocery.live_product import parse_branch
    from grocery.route_validation import check_magnit

    store = Store(id='773579', name='Магнит', address='Сиреневый, 1 к5', latitude=55.8, longitude=37.75)
    expiry = (datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
    badge = {'text':f'{paid} + {free} по карте'}
    listing = dict(id='12345', storeCode=store.id, name='Растишка 210 мл',
        price=advertised, quantity=12, promotion={'isPromotion':True,'oldPrice':ordinary,'endDate':expiry},
        badges=[badge])
    direct = {**listing,'badges':[{**badge,'description':f'Такая цена будет, если купите {count_word} товара сразу '
        'и покажете карту Магнит Плюс. Если возьмёте один товар, цена станет доакционной. '
        'Акция действует только в магазинах Магнит и не сработает, если закажете доставку или самовывоз'}]}
    assert parse_branch(listing,'12345',store,'1')['status'] == 'quantity_required'
    verified = parse_branch(direct,'12345',store,'1')['offer']
    assert verified['price_rub'] == ordinary/100
    assert verified['quantity_promotion']['price_rub'] == advertised/100
    assert checkout_prices(verified,1)['total_rub'] == ordinary/100
    assert checkout_prices(verified,paid+free)['total_rub'] == bundle
    assert checkout_prices(verified,paid+free,allow_loyalty=False)['total_rub'] == round((paid+free)*ordinary/100,2)
    assert checkout_prices(verified,paid+free+1)['total_rub'] is None
    saved = Offer.model_validate(verified)
    assert check_magnit(saved,saved,listing,'1',paid+free)['state'] == 'retailer_catalog_agreement'
    assert check_magnit(saved,saved,{**listing,'price':advertised+2},'1',paid+free)['reason'] == 'catalog_conflict'
    assert parse_branch({**direct, 'promotion':{**direct['promotion'],'endDate':'2000-01-01T00:00:00Z'}},
                        '12345',store,'1')['offer'] is None


@pytest.fixture
def magnit_quantity_detail():
    return {'price':3999, 'weighted':{'isWeighted':False}, 'badges':[{'text':'от 2 шт по карте'}],
            'promotion':{'isPromotion':True, 'endDate':'2026-12-08T03:00:00+03:00'}}


def test_magnit_confirmed_detail_quantity_price_preserves_dated_terms(magnit_quantity_detail):
    from datetime import datetime, timezone
    from grocery.magnit_promotions import confirmed_detail_quantity_price

    clock = datetime(2026, 12, 4, tzinfo=timezone.utc)
    quote = confirmed_detail_quantity_price(magnit_quantity_detail, clock=clock)
    assert quote == {'condition':'от 2 шт по карте','minimum_quantity':2,'requires_loyalty':True,
                     'advertised_price_rub':39.99,'minimum_total_rub':79.98,'valid_until':'2026-12-08T03:00:00+03:00'}

    bundle = {**magnit_quantity_detail, 'price':501,
              'promotion':{**magnit_quantity_detail['promotion'], 'oldPrice':1001}, 'badges':[
                  {'text':'1 + 1 по карте', 'description':'Если купите два товара сразу и покажете карту Магнит Плюс. '
                   'Цена станет доакционной. Только в магазинах Магнит. Не действует на доставку или самовывоз.'},
                  {'text':'Создали для вас'}]}
    quote = confirmed_detail_quantity_price(bundle, clock=clock)
    assert quote == {'condition':'1 + 1 по карте','minimum_quantity':2,'requires_loyalty':True,
                     'advertised_price_rub':5.01,'minimum_total_rub':10.01,'valid_until':'2026-12-08T03:00:00+03:00'}

    bundle['badges'][0].pop('description')
    assert confirmed_detail_quantity_price(bundle, clock=clock) is None


@pytest.mark.parametrize('changes', [
    {'price':3999.5},
    {'price':'39.99 ₽'},
    {'weighted':{'isWeighted':True}},
    {'weighted':{}},
    {'badges':{'text':'от 2 шт по карте'}},
    {'badges':[{'text':'от 2 шт по карте'}, {'text':'1 + 1 по карте'}]},
    {'badges':[{'text':'от 2 шт по карте'}, {'description':'Цена при покупке 3 шт.'}]},
    {'badges':[{'text':'от 2 шт по карте'}, {'text':['неверное поле']}]},
    {'promotion':{'isPromotion':True}},
    {'promotion':{'isPromotion':True, 'endDate':'2026-12-08T00:00:00'}},
    {'promotion':{'isPromotion':True, 'endDate':'2026-12-04T00:00:00Z'}},
    {'promotion':{'isPromotion':True, 'startDate':'2026-12-05T00:00:00Z', 'endDate':'2026-12-08T00:00:00Z'}},
])
def test_magnit_confirmed_detail_quantity_price_rejects_unproven_terms(magnit_quantity_detail, changes):
    from datetime import datetime, timezone
    from grocery.magnit_promotions import confirmed_detail_quantity_price

    clock = datetime(2026, 12, 4, tzinfo=timezone.utc)
    assert confirmed_detail_quantity_price(magnit_quantity_detail | changes, clock=clock) is None
