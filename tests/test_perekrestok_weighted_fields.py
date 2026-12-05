from collections import Counter
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest

from grocery import perekrestok_catalog as catalog
from grocery.budget import BudgetClient
from grocery.catalog_labels import apply_product_labels
from grocery.discounts import checkout_prices, discount_summary
from grocery.engine import Engine
from grocery.models import SearchRequest
from grocery.perekrestok import parse_product
from grocery.perekrestok_labels import PerekrestokLabels, exact_offer_identity
from grocery.perekrestok_photos import PerekrestokPhotos
from grocery.perekrestok_progress import category_variant_identity, import_category_pass
from grocery.ranking import rank
from grocery.shopping import Need, Reference, package_cost
from tests.test_magnolia_category import category_api
from tests.test_perekrestok_labels import minutes_ago
from tests.test_perekrestok_native import BANANAS, STORE, CatalogTreeReader, label_queue_seed, tiny_product_photo


SKU = "3757"
TITLE = "Бананы"
SAP = "2017"
PHOTO = "https://tsx.x5static.net/3757.png"


def weighted_row():
    row = deepcopy(BANANAS)
    row.update(title=TITLE, image={"publicUrl": PHOTO}, balanceState="few")
    return row


def published_weight_promotion():
    row = weighted_row()
    row["title"] = "Апельсины Навелин"
    row["masterData"].update(plu="55655",slug="apelsiny",quantum=600,quantumStep=600)
    row["priceTag"].update(price=21999,discountMinimumAmount=1000,unitPriceWithConditionalDiscount=19139,
                           discountCondition={"minQuantity":1000,"discountPercent":13,
                                              "finalUnitPrice":19139,"basePriceType":"price"},
                           labels=[{"text":"-13% от 1 кг."}])
    return row


def test_published_weight_promotion_appears_in_search_without_guessing_a_total():
    row = published_weight_promotion()
    offer = parse_product(row,STORE.model_copy(update={"distance_m":500}),minutes_ago(2))
    assert offer.price_rub == 219.99 and offer.price_basis == "kg" and offer.amount is None
    assert offer.quantity_promotion is None and offer.weight_promotion.minimum_weight_g == 1000
    assert offer.weight_promotion.price_rub_per_kg == 191.39
    quote = checkout_prices(offer.model_dump(),3)
    assert quote["unit_rub"] == 219.99 and quote["best_unit_rub"] == 191.39
    assert quote["weight_conditional"]["minimum_weight_g"] == 1000
    assert quote["conditional"] is None and quote["total_rub"] is None and not quote["applies"]
    assert [option["kind"] for option in quote["price_options"]] == ["ordinary","weight_threshold"]
    assert checkout_prices(offer.model_dump() | {"price_is_reference_only":True},1).get("weight_conditional") is None
    request = SearchRequest(query="апельсины",sources=["perekrestok"])
    result = rank([offer],request)
    deal, = result["conditional_discount_offers"]
    assert deal["conditional_discount_percent"] == 13 and deal["minimum_purchase_rub"] is None
    assert deal["weight_promotion"]["price_rub_per_kg"] == 191.39
    need = Need(reference=Reference(source=offer.source,offer_id=offer.id,store_id=offer.store.id),
                unit="g",amount=1000)
    assert package_cost(offer,need,request) is None


def test_equal_weight_rates_do_not_hide_other_branch_prices():
    first = parse_product(published_weight_promotion(),STORE.model_copy(update={"distance_m":500}),minutes_ago(2))
    closer = first.model_copy(update={"store":first.store.model_copy(update={"id":"998","distance_m":400})})
    different = first.model_copy(update={"store":first.store.model_copy(update={"id":"555","distance_m":100}),
                                         "price_rub":239.24})
    rates = discount_summary({"nearby_catalog":[first,closer,different]},["nearby_catalog"],10)
    assert {(row["store"]["id"],row["price_rub"]) for row in rates["conditional_discount_offers"]} == {
        ("998",219.99),("555",239.24),
    }


@pytest.mark.parametrize("changes", [
    {"labels":[]},
    {"labels":[{"text":"-13% от 2 кг."}]},
    {"labels":[{"text":"-12% от 1 кг."}]},
    {"labels":[{"text":"-13% от 1 кг. по карте"}]},
    {"unitPriceWithConditionalDiscount":19000},
    {"pricePerQuantum":13200},
])
def test_ambiguous_weight_terms_do_not_supply_a_comparable_price(changes):
    row = published_weight_promotion()
    row["priceTag"].update(changes)
    rejections = Counter()
    assert parse_product(row,STORE,minutes_ago(2),rejections=rejections) is None
    assert sum(rejections.values()) == 1


def category_report(row, stamp):
    offers, observations = catalog.category_product_evidence([row], [SKU], STORE, stamp, Counter())
    report = label_queue_seed()
    report.update(selected_store=STORE.model_dump(), read_method="native_browser", unique_skus_returned=1,
                  checked_boundary_page=None, prior_sku_ids=[], end_of_feed_reported=True,
                  pages=[{"page": 1, "rows_returned": 1, "sku_rows": [SKU], "observed_at": stamp,
                          "offers": offers, "product_observations": observations,
                          "paginator": {"current": 1, "step": 48, "nextPageExists": False}}])
    return report


def weighted_detail(row=None):
    if row is None:
        row = weighted_row()
    data = deepcopy(row)
    data.update(plu=SKU, features=[{
        "title": "Пищевая ценность на 100 г", "items": [
            {"title": "Ккал", "displayValues": ["96 ккал"]},
            {"title": "Белки", "displayValues": ["1,5 г"]},
            {"title": "Жиры", "displayValues": ["0,5 г"]},
            {"title": "Углеводы", "displayValues": ["21 г"]},
        ],
    }])
    return data


def read_detail(data):
    return catalog.product_detail_evidence(data, STORE, SAP, SKU, TITLE, minutes_ago(3), minutes_ago(2),
                                           expected_weighted=True)


def test_category_weighted_identity_and_photo_are_available_without_a_price():
    row = weighted_row()
    row.pop("priceTag")
    stamp = minutes_ago(5)
    report = category_report(row, stamp)
    page, = report["pages"]
    assert page["offers"] == []
    assert page["product_observations"][0]["photo_urls"] == [PHOTO]
    queue = catalog.category_label_queue(report, STORE.id)
    assert queue["candidates"] == {SKU: TITLE} and queue["weighted_skus"] == {SKU}
    assert queue["photo_candidates"] == {SKU: (PHOTO, stamp)}


@pytest.mark.parametrize("corruption", ["piece", "missing_unit", "wrong_unit_code", "nested_plu", "root_plu", "title"])
def test_exact_weighted_detail_rejects_identity_from_the_listing_alone(corruption):
    data = weighted_detail()
    master = data["masterData"]
    if corruption == "piece":
        master.update(unit=1, unitName="шт", quantum=1000, quantumStep=1000)
    elif corruption == "missing_unit":
        master.pop("unitName")
    elif corruption == "wrong_unit_code":
        master["unit"] = 1
    elif corruption == "nested_plu":
        master["plu"] = "4275231"
    elif corruption == "root_plu":
        data["plu"] = "4275231"
    elif corruption == "title":
        data["title"] = "Бананы мини"
    attempt = read_detail(data)
    assert not attempt["variant_verified"] and not attempt["nutrition_verified"]
    assert "nutrition" not in attempt and "package" not in attempt


def test_weighted_variant_does_not_depend_on_the_ordering_step():
    row = weighted_row()
    row["masterData"].pop("quantumStep")
    report = category_report(row,minutes_ago(5))
    assert report["pages"][0]["offers"] == []
    assert catalog.category_label_queue(report,STORE.id)["weighted_skus"] == {SKU}
    detail = read_detail(weighted_detail(row))
    assert detail["variant_verified"] is True and "package" not in detail


def test_weighted_and_packaged_offers_with_the_same_title_have_distinct_keys():
    weighted = parse_product(BANANAS,STORE,minutes_ago(5))
    packed = weighted.model_copy(update={"price_basis":"package","amount":1000,"amount_unit":"g"})
    assert exact_offer_identity(weighted)[2:] == (0,"kg")
    assert exact_offer_identity(packed)[2:] == (1000,"g")
    legacy_variant = {"name":weighted.name,"observed_at":weighted.observed_at}
    old_rate = {"sku_prices":{SKU:weighted.model_dump()}}
    assert category_variant_identity(old_rate,SKU,legacy_variant) == exact_offer_identity(weighted)


@pytest.mark.asyncio
async def test_exact_weighted_label_and_photo_attach_without_inventing_a_package(tmp_path, monkeypatch):
    row = weighted_row()
    listing_stamp = minutes_ago(5)
    report = category_report(row, listing_stamp)
    class Reader(CatalogTreeReader):
        async def rpc(self, route, method="GET", body=None):
            if route == f"catalog/product/plu{SKU}":
                return weighted_detail(row) | {"sapId":SAP}
            return await super().rpc(route,method,body)

    queue = catalog.category_label_queue(report,STORE.id)
    labels = await catalog.read_category_labels(Reader(),queue,[],1)
    detail, = labels["attempts"]
    assert detail["expected_weighted"] is True and detail["sale_basis"] == "kg"
    assert detail["variant_verified"] is True and detail["nutrition_complete"] is True
    units = detail["source_units"]
    assert (units["unit"], units["unitName"], units["quantum"], units["quantumStep"]) == (2, "кг", 500, 500)
    assert "package" not in detail
    assert PerekrestokLabels(tmp_path).publish([detail]) == 1

    async def forbid_worker(*args, **kwargs):
        pytest.fail("Photo verification should use only the mocked CDN")

    monkeypatch.setattr(catalog.Perekrestok, "with_worker", forbid_worker)
    body = tiny_product_photo((80, 90, 100))
    calls = []

    def serve_image(request):
        calls.append(str(request.url))
        assert request.method == "GET" and str(request.url) == PHOTO
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=body)

    async with BudgetClient(transport=httpx.MockTransport(serve_image)) as http:
        checks = await catalog.inspect_catalog(SimpleNamespace(http=http), STORE.id, labels_from=report,
                                               labels_previous=labels, verify_photos=True, max_requests=1)
    assert PerekrestokPhotos(tmp_path).publish(report, checks, STORE.id) == 1

    original = parse_product(row, STORE, listing_stamp)
    changed_row = deepcopy(row)
    changed_row["image"]["publicUrl"] = "https://tsx.x5static.net/new-bananas.png"
    changed_photo = parse_product(changed_row, STORE, listing_stamp)
    other_sku_row = deepcopy(row)
    other_sku_row["masterData"]["plu"] = "4275231"
    other_sku = parse_product(other_sku_row, STORE, listing_stamp)
    packaged = original.model_copy(update={"price_basis": "package", "amount": 500, "amount_unit": "g"})

    verified, new_photo, unrelated, piece = apply_product_labels(
        tmp_path, [original, changed_photo, other_sku, packaged])
    assert verified.nutrition.basis == "100g" and verified.nutrition.kcal == 96
    assert verified.metrics["nutrition_observation"]["observed_at"] == detail["observed_at"]
    proof = verified.metrics["product_photo"]["verification"]
    assert proof["url"] == PHOTO and proof["sha256"] == sha256(body).hexdigest()
    assert verified.model_dump(exclude={"nutrition", "metrics"}) == original.model_dump(exclude={"nutrition", "metrics"})
    assert verified.price_basis == "kg" and verified.price_rub == 159.99 and verified.amount is None
    assert checkout_prices(verified.model_dump(), 2)["total_rub"] is None

    assert new_photo.nutrition == verified.nutrition and new_photo.metrics["product_photo"] == changed_photo.metrics["product_photo"]
    for candidate in (unrelated, piece):
        assert candidate.nutrition.basis == "unknown"
        assert "verification" not in candidate.metrics["product_photo"]
    assert calls == [PHOTO]

    import_category_pass(tmp_path,report,STORE.id)
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            data = (await api.get("/api/catalog-progress")).raise_for_status().json()
        stored, = data["passes"]
        counts = stored["catalog_field_coverage"]
        for field in ("price","availability","nutrition","exact_name","working_photo","complete_card"):
            assert counts[field]["confirmed"] == counts[field]["total"] == 1
        assert counts["nutrition"]["bases"] == {"100g":1,"100ml":0}
        assert stored["end_reached"] and stored["total"] is None and not stored["full_assortment_verified"]
    finally:
        await engine.transport.close()
