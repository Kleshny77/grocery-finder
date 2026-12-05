import pytest

from grocery.models import Location, Nutrition, Offer, SearchRequest, Store
from grocery.normalize import amount_from_name, distance, finalize_offer, nutrition_from_text
from grocery.providers import Vkusvill, extract_nutrition
from grocery.ranking import access_group, metrics, rank


def offer(id="a", name="Творог 180 г", price=90, **kwargs):
    return Offer(id=id, source="test", name=name, price_rub=price,
                 store=Store(id="s", name="Магазин", address="Москва, Амурская, 2", distance_m=500), fulfillment="pickup", store_context_verified=True,
                 availability="confirmed", **kwargs)


@pytest.mark.parametrize("name, expected", [("Творог 4 х 125 г", (500, "g")), ("Творог 125 г × 4", (500, "g")),
                                          ("Крупа Увелка Экстра 5пак*80г", (400, "g")),
                                          ("Крупа 5 пакетиков по 80 г", (400, "g")),
                                          ("Сок 4 шт. × 200 мл", (800, "ml")),
                                          ("Йогурт 0,5 кг", (500, "g")), ("Молоко 0.95 л", (950, "ml")),
                                          ("Творог 5%", (None, "unknown"))])
def test_package_normalization(name, expected):
    assert amount_from_name(name) == expected


def test_saved_magnit_multipack_restores_unit_price_without_changing_the_offer_price():
    raw = {'id':'1000175641','source':'magnit','sales_channel':'magnit_in_store',
           'name':'Крупа Увелка Гречневая ядрица Экстра 5пак*80г',
           'price_rub':89.99,'amount':80,'amount_unit':'g','unit_price':1124.88,'unit_price_unit':'kg',
           'observed_at':'2026-12-05T10:57:00+00:00','stock':7}
    fixed = Offer.model_validate(raw)
    assert (fixed.amount,fixed.amount_unit,fixed.unit_price)==(400,'g',224.97)
    assert (fixed.price_rub,fixed.observed_at,fixed.stock)==(raw['price_rub'],raw['observed_at'],raw['stock'])
    assert Offer.model_validate(raw | {'amount':300}).amount==300
    assert Offer.model_validate(raw | {'sales_channel':'magnit_delivery'}).amount==80
    assert Offer.model_validate(raw | {'name':raw['name']+' масса нетто 450 г'}).amount==80


@pytest.mark.parametrize('name',['Шоколад 180/200г','Филе 0,8–0,9 кг','Филе от 800 до 900 г',
                                'Филе 800 г - 900 г','Йогурт 2 x 180/200 г','Яйца 10/12 шт'])
def test_variable_package_does_not_fabricate_a_unit_price(name):
    assert amount_from_name(name)==(None,'unknown')
    result=finalize_offer(offer(name=name,unit_price=1,unit_price_unit='kg'))
    assert result.unit_price is None and result.unit_price_unit is None
    assert any('диапазон' in w for w in result.warnings)


def test_count_packs_and_shrimp_grades_do_not_confuse_weight():
    eggs=finalize_offer(offer(name='Яйца С2 10шт',price=59.99))
    assert eggs.amount==10 and eggs.unit_price==6 and eggs.unit_price_unit=='piece'
    assert amount_from_name('Креветки 100/200, 300г')==(300,'g')
    measured=finalize_offer(offer(name='Филе 0,8–0,9 кг',amount=850,amount_unit='g',price=425))
    assert measured.unit_price==500


def test_food_queries_exclude_pet_food_and_cosmetics_but_explicit_queries_work():
    pet=offer(name='Корм для кошек Тунец 80г')
    food=offer(id='food',name='Тунец натуральный 180г')
    assert rank([pet,food],SearchRequest(query='тунец'))['matched_offers']==1
    assert rank([pet],SearchRequest(query='корм'))['matched_offers']==1
    mask=offer(name='Маска для лица с огурцом 20мл')
    assert rank([mask],SearchRequest(query='огурцы'))['matched_offers']==0


def test_larger_pack_beats_cheaper_sticker_price():
    small = offer(id="small", name="Творог 100 г", price=50)
    large = offer(id="large", name="Творог 400 г", price=120)
    result = rank([small, large], SearchRequest(query="творог"))
    assert result["winners"]["price"]["kg"].id == "large"


def test_curds_dessert_does_not_win_plain_cottage_cheese_search():
    result = rank([offer(name="Сырок творожный 40 г", price=10), offer(id="real")], SearchRequest(query="творог"))
    assert result["matched_offers"] == 1
    assert result["winners"]["price"]["kg"].id == "real"


def test_invisible_site_hyphenation_does_not_hide_matching_products():
    result = rank([offer(name="Тво\u00adрог клас\u00adси\u00adче\u00adский 180 г")], SearchRequest(query="творог"))
    assert result["matched_offers"] == 1


def test_unknown_fiber_is_not_zero_and_strict_filter_rejects_it():
    o = offer(nutrition=Nutrition(basis="100g", kcal=90, protein=18))
    result = rank([o], SearchRequest(query="творог", min_fiber=0.1))
    assert result["matched_offers"] == 0
    assert o.nutrition.fiber is None
    m = metrics(o, SearchRequest(query="творог"))
    assert m["fiber_per_100kcal"] is None
    assert m["nutrition_score_upper"] > m["nutrition_score"]


def test_nutrition_prefers_leaner_higher_protein_product():
    a = offer(id="lean", nutrition=Nutrition(basis="100g", kcal=85, protein=18, fiber=0))
    b = offer(id="fat", nutrition=Nutrition(basis="100g", kcal=180, protein=12, fiber=0))
    result = rank([b, a], SearchRequest(query="творог", mode="nutrition"))
    assert result["winners"]["nutrition"]["kg"].id == "lean"


def test_manufacturer_variation_is_conservative_and_disclosed():
    n = nutrition_from_text('На 100 г. А: белки 16 г, жиры 5 г; 121 ккал. Б: белки 18 г, жиры 5 г; 130 ккал')
    assert n.protein == 16 and n.kcal == 130
    assert n.ranges["protein"] == [16, 18]


def test_magnit_label_uses_explicit_basis_and_kcal_unit():
    n = extract_nutrition({"details": [{"name": "Пищевая ценность в 100 граммах", "parameters": [
        {"name": "Ккал", "value": "65"}, {"name": "Белки", "value": "12"},
        {"name": "Жиры", "value": "0.5"}, {"name": "Клетчатка", "value": "0"}]}]})
    assert n.basis == "100g"
    assert n.kcal == 65 and n.protein == 12 and n.fiber == 0


def test_unknown_nutrition_basis_cannot_win_nutrition_comparison():
    result = rank([offer(nutrition=Nutrition(kcal=65, protein=12))], SearchRequest(query="творог"))
    assert result["winners"]["nutrition"] == {}


def test_far_pickup_is_not_a_delivery_offer():
    o = offer()
    o.store.distance_m = 3500
    assert access_group(o, SearchRequest(query="творог")) == "catalog_only"


def test_confirmed_local_is_preferred_over_cheaper_far_delivery():
    local = offer(id="local")
    delivery = offer(id="delivery", price=10)
    delivery.fulfillment = "delivery"
    delivery.delivery_address_verified = True
    delivery.delivery_verified_address = SearchRequest(query="творог", catalog_only=False).location.address
    r = rank([delivery, local], SearchRequest(query="творог", catalog_only=False))
    assert r["preferred_group"] == "nearby_confirmed"
    assert r["winners"]["price"]["kg"].id == "local"


def test_stock_and_address_are_required_for_confirmed_delivery():
    o = offer()
    o.fulfillment = "delivery_candidate"
    assert access_group(o, SearchRequest(query="творог", catalog_only=False)) == "delivery_unconfirmed"


def test_nearby_marker_does_not_verify_a_global_catalog_product():
    o = offer()
    o.store_context_verified = False
    result = rank([o], SearchRequest(query="творог", catalog_only=False))
    assert result["group_counts"]["nearby_unconfirmed"] == 1
    assert result["preferred_group"] is None
    assert result["winners"]["price"] == {}
    assert result["recommendation_status"] == "none"


def test_delivery_boolean_cannot_confirm_a_different_building():
    from grocery.models import Location

    o = offer()
    o.fulfillment = "delivery"
    o.delivery_address_verified = True
    o.delivery_verified_address = "Москва, Тестовая улица, 9А корпус 2"
    request = SearchRequest(query="творог", catalog_only=False, location=Location(address="Москва, Тестовая улица, 9А корпус 3"))
    assert access_group(o, request) == "delivery_unconfirmed"
    assert not rank([o], request)["winners"]["price"]
    o.delivery_verified_address = "Москва, ул. Тестовая, д. 9А, корп. 3"
    assert access_group(o, request) == "delivery_confirmed"


def test_missing_delivery_address_cannot_be_confirmed_by_boolean_alone():
    o = offer()
    o.fulfillment = "delivery"
    o.delivery_address_verified = True
    assert access_group(o, SearchRequest(query="творог", catalog_only=False)) == "delivery_unconfirmed"


def test_exploratory_winners_require_explicit_request():
    o = offer()
    o.store_context_verified = False
    result = rank([o], SearchRequest(query="творог", verified_only=False))
    assert result["winners"]["price"]["kg"].id == o.id
    assert result["recommendation_status"] == "exploratory"


def test_verified_delivery_is_preferred_over_unverified_nearby_catalog():
    local = offer(id="local")
    local.store_context_verified = False
    delivery = offer(id="delivery")
    delivery.fulfillment = "delivery"
    delivery.delivery_address_verified = True
    delivery.delivery_verified_address = SearchRequest(query="творог", catalog_only=False).location.address
    result = rank([local, delivery], SearchRequest(query="творог", catalog_only=False))
    assert result["preferred_group"] == "delivery_confirmed"
    assert result["winners"]["price"]["kg"].id == "delivery"


def test_unknown_delivery_fee_does_not_become_free():
    o = offer()
    o.fulfillment = "delivery"
    m = metrics(o, SearchRequest(query="творог"))
    assert m["checkout_total_rub"] is None
    assert not m["delivery_total_known"]


def test_delivery_minimum_is_respected():
    o = offer(delivery_fee_rub=0, minimum_order_rub=500)
    o.fulfillment = "delivery"
    assert metrics(o, SearchRequest(query="творог"))["checkout_total_rub"] is None


def test_delivery_price_includes_fee_when_known():
    a = offer(id="cheap_goods", price=50, delivery_fee_rub=300, minimum_order_rub=0)
    b = offer(id="cheap_delivered", price=90, delivery_fee_rub=0, minimum_order_rub=0)
    for o in (a, b):
        o.fulfillment = "delivery"
        o.delivery_address_verified = True
        o.delivery_verified_address = SearchRequest(query="творог", catalog_only=False).location.address
    r = rank([a, b], SearchRequest(query="творог", catalog_only=False))
    assert r["winners"]["price"]["kg"].id == "cheap_delivered"


def test_units_get_separate_winners():
    a = offer(id="grams", name="Йогурт 200 г", price=50)
    b = offer(id="ml", name="Йогурт 200 мл", price=30)
    r = rank([a, b], SearchRequest(query="йогурт"))
    assert set(r["winners"]["price"]) == {"kg", "liter"}


def test_milk_label_per_100g_is_preserved_without_competing_against_per_100ml():
    by_mass = offer(id="label_100g", name="Молоко 930 мл", price=50,
                    nutrition=Nutrition(basis="100g", kcal=53, protein=3))
    by_volume = offer(id="label_100ml", name="Молоко 930 мл", price=60,
                      nutrition=Nutrition(basis="100ml", kcal=60, protein=3.2))
    result = rank([by_mass, by_volume], SearchRequest(query="молоко"))
    assert result["winners"]["price"]["liter"].id == "label_100g"
    assert result["winners"]["nutrition"]["liter"].id == "label_100ml"
    assert result["winners"]["balanced"]["liter"].id == "label_100ml"
    assert by_mass.nutrition.basis == "100g" and by_mass.nutrition.kcal == 53
    assert by_mass.metrics["nutrition_score"] is None
    assert by_mass.metrics["balanced_score"] is None
    assert "Без плотности" in by_mass.warnings[0]
    filtered = rank([by_mass, by_volume], SearchRequest(query="молоко", max_kcal=100))
    assert filtered["matched_offers"] == 1
    assert filtered["winners"]["price"]["liter"].id == "label_100ml"
    assert filtered["nutrition_basis_mismatch_offers"] == 1


def test_unavailable_and_loyalty_only_do_not_win():
    a = offer(id="no_stock", price=1, stock=0)
    b = offer(id="card", price=2, requires_loyalty=True)
    c = offer(id="regular", price=50)
    r = rank([a, b, c], SearchRequest(query="творог"))
    assert r["winners"]["price"]["kg"].id == "regular"


def test_geodesic_distance_uses_home_building():
    from grocery.models import Location

    location = Location()
    assert distance(location.latitude, location.longitude, location.latitude+0.00004, location.longitude+0.00004) < 10
    assert Location().radius_m == 3000
