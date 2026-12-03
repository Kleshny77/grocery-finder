from grocery.models import Location
from grocery.samokat import selected_context, parse_product


def test_address_must_match_current_showcase_coordinates_and_building():
    address = 'Москва, Тестовая улица, 1А корпус 3'
    c={'coordinates':{'lat':'55.808538','lon':'37.759939'},
       'addresses':[{'city':'Москва','street':'Тестовая улица','house':'1а к3','lat':55.808538,'lon':37.759939}],
       'showcases':[{'type':'MINIMARKET','showcaseId':'a','storeId':'s'}]}
    assert selected_context(c,address)==('Москва, Тестовая улица, 1а к3','a','s')
    assert selected_context(c,'Москва, Тестовая улица, 1А корпус 1') is None
    assert selected_context({**c,'coordinates':{'lat':55.9,'lon':37.8}},address) is None
    assert selected_context({**c,'showcases':c['showcases']*2},address) is None


def test_kopeks_zero_and_mass_basis_are_not_silently_changed():
    p={'type':'PRODUCT','id':'a','slug':'cola','name':'Кола, 1,5 л','prices':{'current':12900,'old':16500},
       'attributes':{'kilocalories':'0.4','protein':'0','carbohydrates':'0.1','netContentUnit':'ML'},'quantity':10}
    a=parse_product(p,Location().address,'100g','https://samokat.ru/product/cola')
    assert a.price_rub==129 and a.regular_price_rub==165 and a.unit_price==86
    assert a.amount_unit=='ml' and a.nutrition.basis=='100g'
    assert a.nutrition.protein==0 and a.nutrition.fiber is None
    assert a.stock is None and a.availability=='unknown'
    assert parse_product(p,Location().address).nutrition.basis=='unknown'
    assert parse_product({**p,'prices':{'current':0}},Location().address) is None
