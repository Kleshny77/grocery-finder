from datetime import datetime, timedelta, timezone

from grocery.models import Nutrition, Offer, Store
from grocery.perekrestok import API
from grocery.perekrestok_labels import PerekrestokLabels, branch_key, exact_identity, verified_label


TITLE = "Творог 5% Молочный знак, 180г"
SKU = "4216657"
ADDRESS = "Москва, Амурская улица, 4"


def minutes_ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def detail(minutes=60, protein=16, selected=False):
    stamp = minutes_ago(minutes)
    return {
        "requested_sku": SKU, "sku": SKU, "title": TITLE, "source": "perekrestok",
        "sales_channel": "direct", "status": "observed", "selected_store_verified": True,
        "selected_store": {"id": "410", "address": ADDRESS}, "selected_sap_id": "2017",
        "product_identity_verified": True, "variant_verified": True, "nutrition_verified": True,
        "source_url": API + "catalog/product/plu" + SKU, "observed_at": stamp, "nutrition_observed_at": stamp,
        "context_checked_at": stamp, "nutrition_basis": "100g", "detail_branch_verified": selected,
        "scope": "selected_store_product_detail" if selected else "general_product_detail",
        "nutrition": {"protein": protein, "basis": "100g", "carbs": 0.0},
    }


def offer(**changes):
    values = {
        "id": "410:" + SKU, "source": "perekrestok", "catalog_product_id": SKU, "name": TITLE,
        "price_rub": 69.99, "amount": 180, "amount_unit": "g", "observed_at": minutes_ago(3),
        "stock_observed_at": minutes_ago(2), "stock": 4, "availability": "confirmed",
        "store": Store(id="410", name="Перекрёсток", address=ADDRESS), "store_context_verified": True,
        "metrics": {"product_photo": {"status": "test"}},
    }
    return Offer(**(values | changes))


def test_exact_label_attaches_across_branches_without_touching_offer_evidence(tmp_path):
    labels = PerekrestokLabels(tmp_path)
    observation = detail()
    assert labels.publish([observation]) == 1
    verify = offer(store=Store(id="998", name="Перекрёсток", address="Москва, Щёлковское шоссе, 4"))
    mismatch = [offer(catalog_product_id="4274201"), offer(amount=170), offer(amount_unit="ml"),
                offer(name=TITLE.replace("5%", "9%")), offer(sales_channel="edadeal"),
                offer(nutrition=Nutrition(basis="100g", protein=4))]
    result, *other = labels.apply_offers([verify, *mismatch])
    assert other == mismatch
    assert result.nutrition.protein == 16 and result.nutrition.carbs == 0 and result.nutrition.fiber is None
    assert result.metrics["product_photo"] == verify.metrics["product_photo"]
    assert result.metrics["nutrition_observation"] == {
        "scope": "general_product_detail", "observed_at": observation["observed_at"], "cache_hit": True,
        "source_url": observation["source_url"],
    }
    assert result.model_dump(exclude={"nutrition", "metrics"}) == verify.model_dump(exclude={"nutrition", "metrics"})


def test_branch_specific_label_does_not_spread_and_old_replay_is_idempotent(tmp_path):
    labels = PerekrestokLabels(tmp_path)
    general = detail()
    branch = detail(minutes=90, protein=18, selected=True)
    assert labels.publish([general, branch]) == 2
    assert labels.publish([general, branch, detail(minutes=120, protein=9)]) == 0
    selected = offer()
    other = offer(store=Store(id="998", name="Перекрёсток", address=ADDRESS))
    changed = offer(store=Store(id="410", name="Перекрёсток", address="Москва, Амурская улица, 6"))
    unverified = offer(store_context_verified=False)
    results = labels.apply_offers([selected, other, changed, unverified])
    assert [row.nutrition.protein for row in results] == [18, 16, 16, 16]
    assert results[0].metrics["nutrition_observation"]["scope"] == "selected_store_product_detail"


def test_full_general_label_cannot_override_conflicting_branch_values(tmp_path):
    labels = PerekrestokLabels(tmp_path)
    generic = detail() | {"nutrition": {"basis": "100g", "protein": 16, "fat": 2, "carbs": 0, "kcal": 82}}
    addressed = detail(selected=True, protein=18)
    assert labels.publish([generic, addressed]) == 2
    read_at = datetime.now(timezone.utc)
    identity = exact_identity(SKU, TITLE)
    found = labels.lookup([identity], read_at)
    assert verified_label(found, identity, branch_key("410", ADDRESS), read_at, require_complete=True) is None
    assert verified_label(found, identity, branch_key("998", ADDRESS), read_at, require_complete=True)[0].protein == 16


def test_labels_with_unverified_or_expired_evidence_do_not_enrich_prices(tmp_path):
    labels = PerekrestokLabels(tmp_path)
    row = offer()
    assert labels.publish([detail() | {"selected_store_verified": False}, detail(minutes=-60),
                           detail() | {"nutrition": {"basis": "100g", "protein": float("inf")}},
                           detail() | {"source_url": API + "catalog/product/plu4274201"}]) == 0
    assert not labels.path.exists() and labels.apply(row) is row
    assert labels.publish([detail(minutes=31 * 24 * 60)]) == 1
    assert labels.apply(row) is row
    labels.path.write_text("invalid sqlite data")
    assert labels.apply(row) is row


def test_native_label_applies_to_the_exact_pack_count(tmp_path):
    labels = PerekrestokLabels(tmp_path)
    title = "Киви, 3шт"
    observation = detail() | {"title":title,"expected_name":title}
    assert labels.publish([observation]) == 1
    package = offer(name=title,amount=3,amount_unit="piece")
    assert labels.apply(package).nutrition.protein == 16
    changed = package.model_copy(update={"name":"Киви, 2шт","amount":2})
    assert labels.apply(changed) is changed


def test_partial_evidence_reuses_only_an_agreeing_whole_label_and_preserves_its_time(tmp_path):
    labels = PerekrestokLabels(tmp_path)
    full = detail(minutes=29*24*60+30,selected=True)
    full['nutrition'] |= {'kcal':90, 'fat':3}
    later = detail(minutes=10, selected=True)
    assert labels.publish([full,later]) == 2

    live_partial = offer(nutrition=Nutrition(basis='100g',protein=16))
    result = labels.apply(live_partial)
    assert result.nutrition.kcal == 90
    assert result.metrics['nutrition_observation']['observed_at'] == full['observed_at']
    assert result.model_dump(exclude={'nutrition','metrics'}) == live_partial.model_dump(exclude={'nutrition','metrics'})
    wrong_basis = offer(nutrition=Nutrition(basis='100ml',protein=16))
    conflicted = offer(nutrition=Nutrition(basis='100g',protein=17))
    assert labels.apply_offers([wrong_basis,conflicted]) == [wrong_basis,conflicted]

    identity = exact_identity(SKU,TITLE)
    context = branch_key('410',ADDRESS)
    future = datetime.now(timezone.utc)+timedelta(days=1)
    saved = labels.lookup([identity],future)
    observed, proof = verified_label(saved,identity,context,future)
    assert observed.kcal is None and observed.protein == 16
    assert proof['observed_at'] == later['observed_at']


def test_conflicting_partial_label_invalidates_only_older_fallback(tmp_path):
    labels = PerekrestokLabels(tmp_path)
    full = detail(minutes=60,selected=True)
    full['nutrition'] |= {'kcal':90, 'fat':3}
    agree = detail(minutes=30,selected=True)
    conflict = detail(minutes=20,selected=True,protein=18)
    later = detail(minutes=10,selected=True)
    assert labels.publish([full,agree,conflict,later]) == 4
    assert labels.publish([full]) == 0
    result = labels.apply(offer())
    assert result.nutrition.protein == 16 and result.nutrition.kcal is None
    assert result.metrics['nutrition_observation']['observed_at'] == later['observed_at']
