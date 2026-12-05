import json
from datetime import datetime, timedelta, timezone
import pytest
from grocery.edadeal import Edadeal, RETAILER, SHOPS
from grocery.models import SearchRequest
from tests.retail_requests import retail_search_request


def dated_offer_row(**period):
    return {'uuid':'00000000-0000-0000-0000-000000000001','itemType':'offer','onlineRetailer':False,
            'partner':{'uuid':RETAILER},'title':'Творог 180г','quantity':180,'quantityUnit':'г',
            'priceData':{'new':{'type':'value','value':8999},'meta':{'currencyCode':'RUB'}},**period}


def test_promotion_expiry_preserves_the_inclusive_last_instant():
    from grocery.discounts import checkout_prices, price_is_current
    from grocery.edadeal import parse_offer
    from grocery.models import Store

    end=datetime(2026,12,3,20,59,59,999000,tzinfo=timezone.utc)
    row=dated_offer_row(dateStart=(end-timedelta(days=2)).timestamp()*1000,dateEnd=end.timestamp()*1000)
    store=Store(id='37PB',name='Пятёрочка',distance_m=5)
    offer=parse_offer(row,store,end.isoformat())
    assert offer is not None
    assert datetime.fromisoformat(offer.price_valid_until)==end+timedelta(microseconds=1)
    assert price_is_current(offer.price_valid_until,end)
    assert checkout_prices(offer.model_dump(),1,at=end)['unit_rub']==89.99
    after=end+timedelta(microseconds=1)
    assert not price_is_current(offer.price_valid_until,after)
    assert checkout_prices(offer.model_dump(),1,at=after)['unit_rub'] is None
    assert parse_offer(row,store,after.isoformat()) is None


@pytest.mark.parametrize('period',[{}, {'dateEnd':None}, {'dateEnd':0},
                                  {'dateStart':datetime(2026,12,1,tzinfo=timezone.utc).timestamp()*1000}])
def test_missing_promotion_end_never_becomes_a_synthetic_deadline(period):
    from grocery.edadeal import parse_offer
    from grocery.models import Store

    stamp='2026-12-03T12:00:00+00:00'
    offer=parse_offer(dated_offer_row(**period),Store(id='37PB',name='Пятёрочка'),stamp)
    assert offer is not None and offer.price_valid_until is None
    assert offer.price_rub==89.99 and offer.observed_at==stamp


def test_valid_promotion_keeps_all_other_offer_fields():
    from grocery.edadeal import parse_offer
    from grocery.models import Store

    stamp='2026-12-03T12:00:00+00:00'
    store=Store(id='37PB',name='Пятёрочка')
    previous=parse_offer(dated_offer_row(),store,stamp)
    current=parse_offer(dated_offer_row(dateEnd=datetime(2026,12,4,tzinfo=timezone.utc).timestamp()*1000),store,stamp)
    assert previous.model_dump(exclude={'price_valid_until'})==current.model_dump(exclude={'price_valid_until'})


@pytest.mark.parametrize('end',['2026-12-03',True,float('nan'),float('inf')])
def test_invalid_promotion_end_is_still_rejected(end):
    from grocery.edadeal import parse_offer
    from grocery.models import Store

    assert parse_offer(dated_offer_row(dateEnd=end),Store(id='37PB',name='Пятёрочка'),
                       '2026-12-03T12:00:00+00:00') is None


def test_crossed_out_price_with_unknown_promotion_is_never_current_price():
    from grocery.edadeal import parse_offer
    from grocery.models import Store, now
    from grocery.ranking import rank
    row = {"uuid":"00000000-0000-0000-0000-000000000001", "itemType":"offer", "onlineRetailer":False,
           "partner":{"uuid":RETAILER}, "title":"Творог 180г", "quantity":180, "quantityUnit":"г",
           "priceData":{"new":{"type":"value","value":8999}, "old":{"value":12999},
                        "meta":{"currencyCode":"RUB"}}}
    store = Store(id="37PB", name="Пятёрочка", distance_m=5)
    offer = parse_offer(row, store, now())
    assert offer.price_is_reference_only and offer.price_rub == 129.99
    assert rank([offer], SearchRequest(query="творог", verified_only=False))["matched_offers"] == 0
    row.pop("discountPercent", None)
    row["priceData"].pop("old")
    current = parse_offer(row, store, now())
    assert not current.price_is_reference_only and current.price_rub == 89.99
    assert rank([current], SearchRequest(query="творог"))["matched_offers"] == 1

@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["card", "shopping_filter", "brand_filter", None])
async def test_exact_shop_filter_and_identity(mismatch):
    shop, address = SHOPS["37PB"]
    req = retail_search_request(query="творог", pyaterochka_store="37PB")
    class Reader(Edadeal):
        async def get(self, path, params, req):
            if path.startswith("shops/"):
                return {"shopUuid":shop, "retailerUuid":RETAILER, "address":address if mismatch != "card" else "Амурская 1А к1",
                        "lat":55.80830824, "lon":37.76008857}
            filters = {"s_shop_uuid":[shop if mismatch != "shopping_filter" else "other"],
                       "s_retailer_uuid":[RETAILER if mismatch != "brand_filter" else "other"]}
            return {"facet":{"request":json.dumps({"text":"творог","filters":filters})},"total":1,
                    "items":[{"uuid":"00000000-0000-0000-0000-000000000001","itemType":"offer","onlineRetailer":False,
                              "partner":{"uuid":RETAILER},"title":"Творог БЗМЖ 180г, 180 мл","quantity":180,"quantityUnit":"г",
                              "priceData":{"new":{"type":"value","value":8999},"meta":{"currencyCode":"RUB"}}}]}
    reader = Reader.__new__(Reader)
    if mismatch:
        with pytest.raises(ValueError):
            await reader.search(req)
    else:
        result = await reader.search(req)
        offer, = result.offers
        assert (offer.store.id, offer.sales_channel, offer.price_rub, offer.unit_price_unit) == ("37PB","edadeal",89.99,"kg")


@pytest.mark.parametrize("title, matches", [
    ("Напиток Coca-Cola без сахара 0.5л", True),
    ("Добрый Кола, 1,5 л", True),
    ("Мармелад со вкусом колы 70 г", False),
    ("Сироп Cola 1 л", False),
    ("Шоколад молочный 90 г", False),
])
def test_cola_only_finds_drinks(title, matches):
    from grocery.models import Offer
    from grocery.ranking import relevance
    assert relevance(Offer(source="test", id="id", name=title, price_rub=45), SearchRequest(query="кола")) is matches


def test_branch_comparison_preserves_sku_and_stores_before_limit():
    from grocery.models import Offer, Store
    from grocery.ranking import rank
    offers = [
        Offer(source="pyaterochka", id=str(i), catalog_product_id="same-cola", name="Cool Cola 1.5л",
              sales_channel="edadeal", fulfillment="pickup", store_context_verified=True,
              store=Store(id=str(i), name="Пятёрочка", address=f"Дом {i}", distance_m=50*i),
              price_rub=price, amount=1500, amount_unit="ml")
        for i, price in enumerate([79, 95, 80], 1)
    ]
    small = offers[0].model_copy(update={"amount":500, "name":"Cool Cola 500мл", "id":"small"})
    result = rank([*offers,small], SearchRequest(query="кола", limit=1, pyaterochka_store="nearby"))
    assert len(result["groups"]["nearby_catalog"]) == 1
    assert len(result["pyaterochka_branch_prices"]) == 3
    assert [o.price_rub for o in result["pyaterochka_same_products"][0]] == [79,80,95]
