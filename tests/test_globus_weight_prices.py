"""Published 5102 DTO shapes; all transport reads are local fixture responses."""
from copy import deepcopy

import pytest

from grocery.discounts import checkout_prices
from grocery.globus_catalog import inspect_product
from grocery.globus_prices import weight_display, weight_price_details
from grocery.providers import Globus
from tests.test_globus_delivery import Transport, request


def fish():
    # globus-5102-full-category-price-fields-2026-12-04.json, public field projection.
    return {"id":"000000000093211919_KG", "name_optional":"Камбала жареная", "name_required":"150-400г",
            "package_type":"weight-by-piece", "unit_basket_text":"шт", "unit_price_text":"100 г",
            "weight_text":"1 шт ~275 г", "basket_min_volume":1, "basket_step":1,
            "price":7999, "order_price":21997, "cost":None, "price_per":None,
            "quantity":0, "quantity_max":59, "state_id":1, "active_text":None, "promotions":[],
            "price_representation":{"style":"regular", "main_value":7999, "additional_value":None,
                                    "special_color":None, "comments":[], "chips_text":None},
            "url":"/products/kambala-zharenaya-150-400g-93211919_KG/"}


def salad():
    row=fish()
    row.update(id="000000000093211053_KG", name_optional="Салат из морской капусты с кальмарами,",
               name_required="вес", package_type="weight", unit_basket_text="уп", weight_text=None,
               basket_min_volume=0.3, basket_step=0.3, price=10599, order_price=105990,
               url="/products/salat-iz-morskoj-kapusty-s-kalmarami-ves-93211053_KG/")
    row["price_representation"]["main_value"]=10599
    return row


def four_pieces():
    row=fish()
    row.update(id="000000000093210992_KG", name_optional="Витки из ветчины 1шт,", name_required="50-80г",
               weight_text="1 шт ~65 г", basket_min_volume=4, price=11999, order_price=7799,
               url="/products/vitki-iz-vetchiny-1sht-50-80g-93210992_KG/")
    row["price_representation"]["main_value"]=11999
    return row


class Store5102(Transport):
    async def json(self,url,**kwargs):
        result=await super().json(url,**kwargs)
        if url.endswith("directories/stores"):
            result["data"]["stores"][0].update(id=5102,name="Глобус Лавка Рождественка")
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("factory,rate,estimated,grams,minimum",[
    (fish,799.90,219.97,275,None), (salad,1059.90,None,None,None),
    (four_pieces,1199.90,77.99,65,4),
])
async def test_native_5102_rates_and_estimates_match_category_search_and_checkout(
        factory,rate,estimated,grams,minimum):
    row=factory();before=deepcopy(row)
    observed=inspect_product(row)
    transport=Store5102(products=[row])
    result=await Globus(transport).search(request())
    assert len(result.offers)==1
    offer=result.offers[0]
    assert offer.store.id=="5102" and offer.store_context_verified
    assert offer.price_basis=="kg" and offer.price_rub==pytest.approx(rate)
    assert offer.unit_price==pytest.approx(rate) and offer.unit_price_unit=="kg"
    assert offer.amount is None and offer.stock is None and offer.stock_observed_at is None
    assert offer.availability=="unknown" and not offer.price_is_reference_only
    assert offer.applied_min_quantity is None and offer.quantity_promotion is None
    details=offer.metrics["weight_price"]
    assert details==observed["weight_price"]
    assert details["display_mass_g"]==100 and details["display_price_rub"]==row["price"]/100
    assert details.get("estimated_piece_rub")==estimated
    assert details.get("estimated_piece_g")==grams
    assert details.get("minimum_pieces")==minimum
    assert observed["display_price_rub"]==observed["ordinary_price_rub"]==pytest.approx(rate)
    for quantity in (1,4):
        quote=checkout_prices(offer.model_dump(),quantity)
        assert quote["unit_rub"]==pytest.approx(rate) and quote["total_rub"] is None
        assert quote["conditional"] is None
    assert result.browser_evidence["branches"][0]["verified_store_id"]=="5102"
    assert transport.searches==1 and row==before


@pytest.mark.parametrize("changes",[
    {"order_price":21999}, {"order_price":"21997"}, {"order_price":True},
    {"weight_text":"1 шт ~275 мл"}, {"weight_text":"1 уп ~275 г"},
    {"weight_text":"1 шт 275 г"},
])
def test_unconfirmed_piece_estimate_does_not_change_the_verified_mass_rate(changes):
    row=fish();row.update(changes)
    display=weight_display(row)
    assert display==(7999,100)
    details=weight_price_details(row,*display,display[0])
    assert details=={"display_price_rub":79.99,"display_mass_g":100,"sold_by_piece":True}
    observed=inspect_product(row)
    assert observed["ordinary_price_rub"]==pytest.approx(799.90)
    assert "estimated_piece_rub" not in observed["weight_price"]


@pytest.mark.asyncio
async def test_quantity_comparison_uses_verified_mass_steps_and_does_not_quote_a_variable_piece():
    from grocery.shopping import Need, Reference, package_cost

    measured = salad()
    measured["unit_basket_text"] = "кг"
    result = await Globus(Store5102(products=[measured, fish()])).search(request())
    by_id = {offer.id: offer for offer in result.offers}
    for offer_id, amount, purchased, total in (
            (measured["id"], 280, 300, 317.97),
            (measured["id"], 425, 600, 635.94),
            (fish()["id"], 275, None, None)):
        need = Need(reference=Reference(source="globus", offer_id=offer_id), amount=amount, unit="g")
        quote = package_cost(by_id[offer_id], need, request())
        if purchased is None:
            assert quote is None
            continue
        assert quote["purchased_amount"] == purchased and quote["extra_amount"] == purchased - amount
        assert quote["total_rub"] == pytest.approx(total)


@pytest.mark.asyncio
async def test_basket_unit_without_mass_does_not_turn_the_rate_into_a_quantity_quote():
    from grocery.shopping import Need, Reference, package_cost

    row = salad()
    offer, = (await Globus(Store5102(products=[row])).search(request())).offers
    need = Need(reference=Reference(source="globus", offer_id=offer.id), amount=300, unit="g")
    assert offer.price_rub == 1059.90 and offer.price_basis == "kg"
    assert package_cost(offer, need, request()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changes",[
    {"price":"7999"}, {"price":7999.0}, {"price":True}, {"price":0},
    {"unit_price_text":"100 мл"}, {"unit_price_text":"1 шт"}, {"unit_price_text":"не указано"},
    {"package_type":"piece"}, {"package_type":"unknown"},
])
async def test_conflicting_native_price_type_or_mass_basis_is_not_sold_as_a_package(changes):
    row=fish();row.update(changes)
    observed=inspect_product(row)
    result=await Globus(Store5102(products=[row])).search(request())
    assert result.offers==[]
    assert "ordinary_price_rub" not in observed and "display_price_rub" not in observed


@pytest.mark.asyncio
@pytest.mark.parametrize("main",[7998,7999.0,True,None])
async def test_price_representation_must_strictly_confirm_the_same_rate(main):
    row=fish();row["price_representation"]["main_value"]=main
    assert weight_display(row) is None
    assert "ordinary_price_rub" not in inspect_product(row)
    assert (await Globus(Store5102(products=[row])).search(request())).offers==[]


@pytest.mark.asyncio
async def test_native_kg_sku_cannot_fall_back_to_an_apparently_valid_piece_dto():
    row=fish();row.update(package_type="piece",unit_price_text="1 шт",order_price=7999)
    assert (await Globus(Store5102(products=[row])).search(request())).offers==[]
    observed=inspect_product(row)
    assert "ordinary_price_rub" not in observed and "display_price_rub" not in observed


@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["promotion","unknown_comment","unknown_style","unknown_extra"])
async def test_conditional_or_unexplained_source_rate_is_never_an_ordinary_price(kind):
    row=fish()
    if kind=="promotion":row["promotions"]=[{"type":1}]
    elif kind=="unknown_comment":row["price_representation"]["comments"]=["условия уточняются"]
    elif kind=="unknown_style":row["price_representation"]["style"]="unrecognized"
    else:row["price_representation"]["additional_value"]=8999
    observed=inspect_product(row)
    assert "ordinary_price_rub" not in observed
    assert observed["price_conditions_unverified"] is True
    result=await Globus(Store5102(products=[row])).search(request())
    assert len(result.offers)==1
    offer=result.offers[0]
    assert offer.price_is_reference_only is True
    assert checkout_prices(offer.model_dump(),1)["unit_rub"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("loyalty,rate,estimate",[(False,899.90,None),(True,799.90,219.97)])
async def test_weighted_card_terms_do_not_relabel_the_card_piece_estimate_as_an_ordinary_cost(
        loyalty,rate,estimate):
    row=fish();row.update(cost=8999,promotions=[{"type":1}])
    row["price_representation"].update(style="special",comments=["без карты"],additional_value=8999)
    observed=inspect_product(row)
    assert observed["display_price_rub"]==pytest.approx(799.90)
    assert observed["ordinary_price_rub"]==pytest.approx(899.90)
    result=await Globus(Store5102(products=[row])).search(request().model_copy(update={"allow_loyalty":loyalty}))
    offer=result.offers[0]
    assert offer.price_rub==pytest.approx(rate) and offer.requires_loyalty is loyalty
    assert offer.regular_price_rub==(pytest.approx(899.90) if loyalty else None)
    assert offer.metrics["weight_price"].get("estimated_piece_rub")==estimate
    assert offer.amount is None and offer.stock is None
    assert checkout_prices(offer.model_dump(),1)["total_rub"] is None
