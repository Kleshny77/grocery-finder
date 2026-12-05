from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import BudgetClient
from grocery.catalog_labels import verified_label_origin
from grocery.engine import Engine
from grocery.lenta import NUTRITION_MISSING_WARNING
from grocery.lenta_nutrition import LentaNutritionEvidence, PUBLIC_CARD_SCOPE
from grocery.lenta_photos import LentaPhotos, offer_target
from grocery.list_workflow import nutrition_summary, verified_nutrition
from grocery.models import Nutrition, SearchRequest
from grocery.product_media import attach_photo
from grocery.ranking import rank
from tests.test_globus_label_routes import install_search_product_route
from tests.test_lenta_photos import IMAGE, SKU, STORE, TITLE, listed_offer, save_search
from tests.test_product_media import png


PICTURED = {"basis": "100g", "kcal": 350, "protein": 24, "fat": 28, "carbs": 0}


def published(values, *, archived=False, sku=SKU):
    days_ago = 30 if archived else 1
    return {"source_url": f"https://lenta.com/product/syr-tomlenoe-moloko-{sku}/",
            "read_at": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
            "archived": archived, "values": values}


def store_photo(runtime, offer, *, image=IMAGE, content=None):
    proof = {"state": "working", "url": image, "mime": "image/png",
             "sha256": sha256(png() if content is None else content).hexdigest(),
             "checked_at": datetime.now(timezone.utc).isoformat()}
    assert LentaPhotos(runtime).record(offer, proof, offer.observed_at)
    return proof


def test_lenta_piece_counts_reuse_legacy_photo_and_nutrition(tmp_path):
    offer = listed_offer().model_copy(update={
        'name':'Яйцо куриное, 10 шт.', 'price_basis':'package', 'amount':10.0, 'amount_unit':'piece',
    })
    attach_photo(offer,offer.id,offer.name,[IMAGE],offer.observed_at)
    target = offer_target(offer)
    key = target.identity()
    assert key == replace(target,amount=10).identity()
    legacy = json.loads(key)
    legacy[-2] = 10.0
    store = LentaPhotos(tmp_path)
    proof = store_photo(tmp_path,offer)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute('UPDATE photos SET identity=? WHERE identity=?',(json.dumps(legacy),key))

    enriched, = store.apply_offers([offer])
    assert enriched.metrics['product_photo']['verification'] == proof
    ledger = LentaNutritionEvidence(tmp_path)
    assert ledger.record_agreement(STORE.id,SKU,IMAGE,proof['sha256'],PICTURED,[published(PICTURED)])['inserted']
    matched, = ledger.apply_offers([enriched])
    assert matched.nutrition == Nutrition(**PICTURED)

    newer = store_photo(tmp_path,offer,content=png(b'\x00\x00\x00\x00'))
    assert store.label_photo(STORE.id,SKU,IMAGE,proof['sha256']) is None
    latest, = store.apply_offers([enriched])
    assert latest.metrics['product_photo']['verification'] == newer
    tested, = ledger.apply_offers([latest])
    assert tested.nutrition == Nutrition()


def test_lenta_nutrition_record_requires_current_photo_proof_bound_to_branch_and_sku(tmp_path):
    original = listed_offer()
    ledger = LentaNutritionEvidence(tmp_path)
    cards = [published(PICTURED | {"kcal": 390})]
    digest = sha256(png()).hexdigest()
    with pytest.raises(ValueError, match="фотографии и филиала"):
        ledger.record(STORE.id, SKU, IMAGE, digest, PICTURED, cards)
    old_checked = datetime.now(timezone.utc) - timedelta(days=31)
    old_listed = (old_checked - timedelta(minutes=1)).isoformat()
    expired = {"state": "working", "url": IMAGE, "mime": "image/png", "sha256": digest,
               "checked_at": old_checked.isoformat()}
    assert LentaPhotos(tmp_path).record(listed_offer(stamp=old_listed), expired, old_listed)
    with pytest.raises(ValueError, match="фотографии и филиала"):
        ledger.record(STORE.id, SKU, IMAGE, digest, PICTURED, cards)
    proof = store_photo(tmp_path, original)
    other_sku = "527671"
    for store_id, sku, url, photo_digest in (
        ("327", SKU, IMAGE, digest),
        (STORE.id, other_sku, IMAGE.replace(SKU, other_sku), digest),
        (STORE.id, SKU, IMAGE.replace("package.png", "other.png"), digest),
        (STORE.id, SKU, IMAGE, "a" * 64),
    ):
        with pytest.raises(ValueError, match="фотографии и филиала"):
            ledger.record(store_id, sku, url, photo_digest, PICTURED, cards)
    assert not ledger.path.exists()

    seeded = ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, cards)
    assert seeded["inserted"] and seeded["different_fields"] == ["kcal"]
    assert not ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, cards)["inserted"]


def test_lenta_nutrition_rejects_noncomparable_or_wrong_sku_readings(tmp_path):
    ledger = LentaNutritionEvidence(tmp_path)
    proof = store_photo(tmp_path, listed_offer())
    for readings in (
        [published(PICTURED)],
        [published(PICTURED | {"basis": "100ml", "kcal": 390})],
        [published({"basis": "100g", "kcal": 350, "carbs": None})],
    ):
        with pytest.raises(ValueError, match="основе КБЖУ не расходится"):
            ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, readings)
    wrong_sku = [published(PICTURED | {"kcal": 390}, sku="527671")]
    with pytest.raises(ValueError, match="не подтверждает артикул"):
        ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, wrong_sku)
    assert not ledger.path.exists()


def test_published_lenta_nutrition_requires_separate_matching_manufacturer_evidence(tmp_path):
    original = listed_offer()
    proof = store_photo(tmp_path,original)
    ledger = LentaNutritionEvidence(tmp_path)
    maker = {'source_url':'https://example.com/products/exact-variant/', 'read_at':datetime.now(timezone.utc).isoformat(),
             'values':PICTURED}
    for wrong in (maker | {'values': PICTURED | {'fat':31}}, maker | {'source_url':published(PICTURED)['source_url']}):
        with pytest.raises(ValueError):
            ledger.record_published_agreement(STORE.id,SKU,IMAGE,proof['sha256'],PICTURED,[published(PICTURED)],wrong)
    stored = ledger.record_published_agreement(STORE.id,SKU,IMAGE,proof['sha256'],PICTURED,[published(PICTURED)],maker)
    assert stored['state'] == 'published_agree' and 'package_photo' not in stored
    enriched, = LentaNutritionEvidence(tmp_path).apply_offers([original])
    assert enriched.nutrition == Nutrition(**PICTURED)
    assert verified_label_origin(enriched)['scope'] == 'lenta_published_product_nutrition'
    assert enriched.metrics['nutrition_evidence']['catalog_panel']['photo'] == proof
    assert enriched.price_rub == original.price_rub and enriched.observed_at == original.observed_at


def test_lenta_catalog_panel_conflict_is_counted_and_revokes_previously_accepted_nutrition(tmp_path):
    from grocery.lenta_category_fields import category_field_coverage

    original = listed_offer()
    proof = store_photo(tmp_path, original)
    ledger = LentaNutritionEvidence(tmp_path)
    maker = {'source_url':'https://example.com/products/exact-variant/', 'read_at':proof['checked_at'],
             'values':PICTURED}
    cards = [published(PICTURED)]
    args = (STORE.id, SKU, IMAGE, proof['sha256'], PICTURED, cards)
    ledger.record_published_agreement(*args, maker)
    agreed, = ledger.apply_offers([original])
    assert agreed.nutrition == Nutrition(**PICTURED)
    with pytest.raises(ValueError, match='основе КБЖУ не расходится'):
        ledger.record_published_conflict(*args, maker)
    different = PICTURED | {'protein':23.9}
    recorded = ledger.record_published_conflict(*args, maker | {'values':different})
    assert recorded['different_fields'] == ['protein']
    assert 'package_photo' not in recorded and recorded['catalog_panel']['photo'] == proof
    assert recorded['published_cards'][-1]['source']=='manufacturer_catalog'

    exposed, = LentaNutritionEvidence(tmp_path).apply_offers([agreed])
    assert exposed.metrics['nutrition_evidence'] == {key:value for key,value in recorded.items() if key!='inserted'}
    assert 'nutrition_observation' not in exposed.metrics
    assert exposed.nutrition == Nutrition()
    assert exposed.price_rub == original.price_rub and exposed.observed_at == original.observed_at

    row = {'key':'category', 'store':STORE.model_dump(), 'ids':[SKU], 'starts_at_zero':True, 'total':1,
           'last_observed_at':datetime.fromisoformat(original.observed_at).timestamp(),
           'variant_anchors':{SKU:{'exact_name':True, 'name':TITLE, 'price_basis':'kg', 'images':[IMAGE]}}}
    summary = category_field_coverage(tmp_path, [row], datetime.now(timezone.utc).timestamp())['category']
    assert summary['lenta_nutrition_sources'] == {'package_photo':0,'manufacturer_and_retailer':0,'conflicts':1}
    assert summary['catalog_field_coverage']['nutrition']['confirmed'] == 0
    assert summary['catalog_field_coverage']['working_photo']['confirmed'] == 1


def test_lenta_nutrition_surfaces_conflict_without_choosing_values_or_rebinding(tmp_path):
    original = listed_offer()
    proof = store_photo(tmp_path, original)
    cards = [published(PICTURED | {"kcal": 390, "fat": 31}),
             published(PICTURED | {"basis": "100ml", "protein": 20}, archived=True)]
    ledger = LentaNutritionEvidence(tmp_path)
    saved = ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, cards)
    enriched, = ledger.apply_offers([original])
    evidence = enriched.metrics["nutrition_evidence"]
    assert evidence == {key: value for key, value in saved.items() if key != "inserted"}
    assert evidence["state"] == "conflicting" and evidence["different_fields"] == ["kcal", "fat"]
    assert evidence["package_photo"]["photo"] == proof and evidence["package_photo"]["values"] == PICTURED
    assert evidence["published_cards"] == [{"source": "published_catalog", **card} for card in cards]
    assert "nutrition_evidence" not in original.metrics and "values" not in evidence
    assert enriched.nutrition.basis == "unknown"
    assert enriched.model_dump(exclude={"metrics"}) == original.model_dump(exclude={"metrics"})
    assert enriched.metrics == original.metrics | {"nutrition_evidence": evidence}

    changed = [listed_offer(title=TITLE.replace("50%", "45%")),
               listed_offer(image=IMAGE.replace("package.png", "replacement.png")),
               listed_offer(store=STORE.model_copy(update={"id": "327"})),
               listed_offer(store=STORE.model_copy(update={"address": "Москва, Измайловский проезд, 5"})),
               original.model_copy(update={"store_context_verified": False})]
    previously_enriched = [item.model_copy(update={"metrics": item.metrics | {"nutrition_evidence": evidence}})
                           for item in changed]
    assert ledger.apply_offers(previously_enriched) == changed
    assert ledger.apply_offers([enriched]) == [enriched]

    new_proof = store_photo(tmp_path, original, content=png(bytes((0, 0, 0, 0))))
    assert new_proof["sha256"] != proof["sha256"]
    assert ledger.apply_offers([enriched]) == [original]


def test_lenta_nutrition_conflict_preserves_price_rank_and_excludes_nutrition_rank(tmp_path):
    original = listed_offer().model_copy(update={"nutrition": Nutrition(**PICTURED)})
    proof = store_photo(tmp_path, original)
    ledger = LentaNutritionEvidence(tmp_path)
    ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, [published(PICTURED | {"fat": 31})])
    enriched, = ledger.apply_offers([original])
    request = SearchRequest(query="сыр", sources=["lenta"], mode="nutrition", allow_loyalty=True,
                            location={"address": STORE.address, "latitude": STORE.latitude,
                                      "longitude": STORE.longitude, "radius_m": 100})

    baseline = rank([original.model_copy(deep=True)], request)
    assert baseline["winners"]["nutrition"]["kg"].id == SKU
    result = rank([enriched], request)
    assert result["winners"]["price"]["kg"].price_rub == original.price_rub
    assert result["winners"]["nutrition"] == result["winners"]["balanced"] == {}
    assert not rank([enriched], request.model_copy(update={"min_protein": 20}))["matched_offers"]
    assert enriched.nutrition == original.nutrition


def test_lenta_nutrition_agreement_requires_complete_matching_readings_and_exact_photo(tmp_path):
    original = listed_offer()
    ledger = LentaNutritionEvidence(tmp_path)
    digest = sha256(png()).hexdigest()
    cards = [published(PICTURED), published(PICTURED, archived=True)]
    with pytest.raises(ValueError):
        ledger.record_agreement(STORE.id, SKU, IMAGE, digest, PICTURED, cards)
    proof = store_photo(tmp_path, original)
    for store_id, url, photo_digest in (
        ("327", IMAGE, proof["sha256"]),
        (STORE.id, IMAGE.replace("package.png", "replacement.png"), proof["sha256"]),
        (STORE.id, IMAGE, "a" * 64),
    ):
        with pytest.raises(ValueError):
            ledger.record_agreement(store_id, SKU, url, photo_digest, PICTURED, cards)

    incomplete = {field: value for field, value in PICTURED.items() if field != "carbs"}
    for package, readings in (
        (incomplete, cards),
        (PICTURED, [*cards, published(incomplete)]),
        (PICTURED, [*cards, published(PICTURED | {"basis": "100ml"})]),
        (PICTURED, [*cards, published(PICTURED | {"carbs": 1})]),
        (PICTURED, [*cards, published(PICTURED, sku="527671")]),
    ):
        with pytest.raises(ValueError):
            ledger.record_agreement(STORE.id, SKU, IMAGE, proof["sha256"], package, readings)
    assert ledger.apply_offers([original]) == [original]

    recorded = ledger.record_agreement(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, cards)
    assert recorded["inserted"] and recorded["state"] == "agree"
    assert not ledger.record_agreement(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, cards)["inserted"]
    enriched, = LentaNutritionEvidence(tmp_path).apply_offers([original])
    assert enriched.nutrition.model_dump(include=set(PICTURED)) == PICTURED
    assert enriched.nutrition.carbs == 0
    assert enriched.metrics["nutrition_evidence"]["state"] == "agree"
    origin = enriched.metrics["nutrition_observation"]
    assert origin["scope"] == "lenta_product_label"
    assert verified_label_origin(enriched) == origin
    trade_fields = {"metrics", "nutrition", "warnings"}
    assert enriched.model_dump(exclude=trade_fields) == original.model_dump(exclude=trade_fields)
    assert NUTRITION_MISSING_WARNING in original.warnings
    assert enriched.warnings == [warning for warning in original.warnings if warning != NUTRITION_MISSING_WARNING]
    assert enriched.metrics["weight_price"] == original.metrics["weight_price"]
    assert "nutrition_observation" not in original.metrics and original.nutrition.basis == "unknown"


def test_lenta_nutrition_agreement_is_removed_when_gallery_branch_or_proof_changes(tmp_path, monkeypatch):
    original = listed_offer()
    proof = store_photo(tmp_path, original)
    ledger = LentaNutritionEvidence(tmp_path)
    ledger.record_agreement(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, [published(PICTURED)])
    enriched, = ledger.apply_offers([original])
    assert enriched.nutrition.model_dump(include=set(PICTURED)) == PICTURED
    projected = {key: enriched.metrics[key] for key in ("nutrition_evidence", "nutrition_observation")}

    new_gallery = listed_offer(image=IMAGE.replace("package.png", "replacement.png"))
    other_branch = listed_offer(store=STORE.model_copy(update={"id": "327"}))
    other_title = listed_offer(title=TITLE.replace("50%", "45%"))
    replacements = [new_gallery, other_branch, other_title]
    carried = [current.model_copy(update={"metrics": current.metrics | projected, "nutrition": enriched.nutrition,
                                         "warnings": enriched.warnings})
               for current in replacements]
    for revoked, current in zip(ledger.apply_offers(carried), replacements, strict=True):
        assert revoked.model_dump(exclude={"warnings"}) == current.model_dump(exclude={"warnings"})
        assert sorted(revoked.warnings) == sorted(current.warnings)
    assert ledger.apply_offers([enriched]) == [enriched]

    after_expiry = (datetime.fromisoformat(proof["checked_at"]) + timedelta(days=31)).timestamp()
    monkeypatch.setattr("grocery.lenta_nutrition.time", SimpleNamespace(time=lambda: after_expiry))
    expired, = ledger.apply_offers([enriched])
    assert expired.model_dump(exclude={"warnings"}) == original.model_dump(exclude={"warnings"})
    assert sorted(expired.warnings) == sorted(original.warnings)


def test_lenta_nutrition_agreement_never_overrides_an_unresolved_conflict(tmp_path):
    original = listed_offer()
    proof = store_photo(tmp_path, original)
    ledger = LentaNutritionEvidence(tmp_path)
    cards = [published(PICTURED)]
    ledger.record_agreement(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, cards)
    previously_agreed, = ledger.apply_offers([original])
    assert previously_agreed.nutrition.model_dump(include=set(PICTURED)) == PICTURED

    ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, [published(PICTURED | {"fat": 31})])
    later = ledger.record_agreement(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED,
                                    [*cards, published(PICTURED, archived=True)])
    assert later["inserted"]
    from_clean, from_agreement = ledger.apply_offers([original, previously_agreed])
    assert from_clean.model_dump(exclude={"warnings"}) == from_agreement.model_dump(exclude={"warnings"})
    assert sorted(from_clean.warnings) == sorted(from_agreement.warnings)
    assert from_clean.nutrition.basis == "unknown"
    assert from_clean.metrics["nutrition_evidence"]["state"] == "conflicting"
    assert from_clean.metrics["nutrition_evidence"]["different_fields"] == ["fat"]
    assert "nutrition_observation" not in from_clean.metrics


@pytest.mark.parametrize("same_photo", [False, True], ids=["different-gallery-photos", "different-readings-of-one-photo"])
def test_lenta_nutrition_incompatible_agreements_remain_unresolved(tmp_path, same_photo):
    original = listed_offer()
    other_url = IMAGE if same_photo else IMAGE.replace("package.png", "side.png")
    if not same_photo:
        original.metrics["product_photo"]["images"] = [IMAGE, other_url]
    first = store_photo(tmp_path, original)
    second = first if same_photo else store_photo(tmp_path, original, image=other_url, content=png(bytes((0, 0, 0, 0))))
    ledger = LentaNutritionEvidence(tmp_path)
    recorded = ledger.record_agreement(STORE.id, SKU, IMAGE, first["sha256"], PICTURED, [published(PICTURED)])
    assert recorded["inserted"] and recorded["state"] == "agree"
    previously_agreed, = ledger.apply_offers([original])
    assert previously_agreed.nutrition.fat == PICTURED["fat"]

    alternate = PICTURED | {"fat": 31}
    recorded = ledger.record_agreement(STORE.id, SKU, other_url, second["sha256"], alternate, [published(alternate)])
    assert recorded["inserted"] and recorded["state"] == "agree"
    for offer in ledger.apply_offers([original, previously_agreed]):
        evidence = offer.metrics["nutrition_evidence"]
        assert evidence["state"] == "conflicting" and evidence["different_fields"] == ["fat"]
        panels = sorted(evidence["competing_labels"], key=lambda panel: panel["package_photo"]["values"]["fat"])
        assert [panel["package_photo"]["values"] for panel in panels] == [PICTURED, alternate]
        assert [panel["package_photo"]["photo"] for panel in panels] == [first, second]
        assert evidence.get("values") is None and offer.nutrition == Nutrition()
        assert "nutrition_observation" not in offer.metrics
        assert offer.price_rub == original.price_rub and offer.observed_at == original.observed_at


def test_lenta_nutrition_summary_cannot_use_media_fallback_during_conflict(tmp_path):
    original = listed_offer()
    media_label = Nutrition(**PICTURED)
    media = {"nutrition": media_label.model_dump()}
    assert verified_nutrition(original, media).nutrition == media_label

    proof = store_photo(tmp_path, original)
    ledger = LentaNutritionEvidence(tmp_path)
    ledger.record(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, [published(PICTURED | {"fat": 31})])
    conflicting, = ledger.apply_offers([original])
    resolved = verified_nutrition(conflicting, media)
    assert resolved == conflicting and resolved.nutrition.basis == "unknown"
    assert nutrition_summary(resolved)["price_per_g_protein_rub"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("agrees", [False, True])
async def test_lenta_nutrition_in_saved_product_api_is_local_and_branch_scoped(tmp_path, agrees):
    engine = Engine(tmp_path)
    await engine.transport.http.aclose()

    def reject_retailer(request):
        pytest.fail(f"Saved product details attempted retailer traffic to {request.url.host}")

    engine.transport.http = BudgetClient(transport=httpx.MockTransport(reject_retailer))
    original = listed_offer()
    other_branch = listed_offer(store=STORE.model_copy(update={"id": "327"}))
    proof = store_photo(tmp_path, original)
    ledger = LentaNutritionEvidence(tmp_path)
    method = ledger.record_agreement if agrees else ledger.record
    reading = PICTURED if agrees else PICTURED | {"fat": 31}
    method(STORE.id, SKU, IMAGE, proof["sha256"], PICTURED, [published(reading, archived=True)])
    _, search_id, _ = save_search(engine, other_branch, original)
    app = FastAPI()
    install_search_product_route(app, engine)
    route = f"/api/search/{search_id}/product"
    parameters = {"source": "lenta", "offer_id": SKU, "sales_channel": original.sales_channel}
    try:
        async with httpx.AsyncClient(base_url="http://local", transport=httpx.ASGITransport(app=app)) as api:
            matching = (await api.get(route, params=parameters | {"store_id": STORE.id})).raise_for_status().json()
            different = (await api.get(route, params=parameters | {"store_id": "327"})).raise_for_status().json()
            repeated = (await api.get(route, params=parameters | {"store_id": STORE.id})).raise_for_status().json()
        product = matching["product"]
        evidence = product["metrics"]["nutrition_evidence"]
        if agrees:
            assert evidence["state"] == "agree"
            assert {field: product["nutrition"][field] for field in PICTURED} == PICTURED
            assert product["metrics"]["nutrition_observation"]["scope"] == "lenta_product_label"
        else:
            assert evidence["different_fields"] == ["fat"]
            assert product["nutrition"] == original.nutrition.model_dump()
        assert product["observed_at"] == original.observed_at and product["price_rub"] == original.price_rub
        assert "nutrition_evidence" not in different["product"]["metrics"]
        assert different["product"]["nutrition"] == other_branch.nutrition.model_dump()
        assert matching == repeated
        assert engine._get_snapshot(search_id).results[0].offers == [other_branch, original]
    finally:
        await engine.transport.close()


def test_public_card_can_complete_exact_pack_without_counting_a_package_photo(tmp_path):
    title = 'Яйцо куриное С1 ЛЕНТА FRESH, 10шт'
    original = listed_offer().model_copy(update={
        'name':title,'amount':10,'amount_unit':'piece','price_basis':'package','metrics':{}})
    target = replace(offer_target(original),amount=10)
    original = original.model_copy(update={'amount':10.0})
    assert target.identity() == offer_target(original).identity()
    reference = published(PICTURED) | {'published_name':title}
    ledger = LentaNutritionEvidence(tmp_path)
    assert ledger.record_public_card(target,reference)['inserted']
    assert not ledger.record_public_card(target,reference)['inserted']
    assert not (tmp_path/'lenta-photos.sqlite3').exists()
    wrong_variant = original.model_copy(update={'name':title.replace('10шт','20шт'),'amount':20})
    other_branch = original.model_copy(update={'store':STORE.model_copy(update={'id':'327'})})
    enriched, wrong, other = ledger.apply_offers([original,wrong_variant,other_branch])
    assert wrong is wrong_variant
    assert enriched.nutrition.protein == other.nutrition.protein == 24
    assert verified_label_origin(enriched) == {
        'scope':PUBLIC_CARD_SCOPE,'source_url':reference['source_url'],'observed_at':reference['read_at'],
        'cache_hit':True,'archived':False}
    assert enriched.model_dump(exclude={'nutrition','metrics','warnings'}) == original.model_dump(exclude={'nutrition','metrics','warnings'})
    with pytest.raises(ValueError,match='размер упаковки'):
        ledger.record_public_card(offer_target(wrong_variant),reference)
    with pytest.raises(ValueError,match='все четыре'):
        ledger.record_public_card(target,reference | {'values':{'basis':'100g','protein':24}})
    with pytest.raises(ValueError,match='артикул'):
        ledger.record_public_card(target,reference | {'source_url':reference['source_url'].replace(SKU,'999999')})


def test_public_card_conflict_removes_previously_projected_label(tmp_path):
    title = 'Яйцо куриное С1 ЛЕНТА FRESH, 10шт'
    original = listed_offer().model_copy(update={
        'name':title,'amount':10,'amount_unit':'piece','price_basis':'package','metrics':{}})
    target = offer_target(original)
    ledger = LentaNutritionEvidence(tmp_path)
    reference = published(PICTURED) | {'published_name':title}
    assert ledger.record_public_card(target,reference)['inserted']
    enriched, = ledger.apply_offers([original])
    assert ledger.record_public_card(target,reference | {'values':PICTURED | {'fat':21}})['inserted']
    conflict, = ledger.apply_offers([enriched])
    assert conflict.nutrition.basis=='unknown'
    assert conflict.metrics['nutrition_evidence']['state']=='conflicting'
    assert conflict.metrics['nutrition_evidence']['different_fields']==['fat']
    assert verified_label_origin(conflict) is None


def test_public_card_batch_validation_leaves_no_partial_import(tmp_path):
    title = 'Яйцо куриное С1 ЛЕНТА FRESH, 10шт'
    first = listed_offer().model_copy(update={
        'name':title,'amount':10,'amount_unit':'piece','price_basis':'package','metrics':{}})
    second_sku = '516649'
    second_title = 'Яйцо куриное С0 ЛЕНТА FRESH, 10шт'
    second = first.model_copy(update={'id':second_sku,'catalog_product_id':second_sku,'name':second_title})
    first_target, second_target = offer_target(first), offer_target(second)
    first_reading = published(PICTURED) | {'published_name':title}
    second_reading = published(PICTURED | {'kcal':355},sku=second_sku) | {'published_name':second_title}
    ledger = LentaNutritionEvidence(tmp_path)

    with pytest.raises(ValueError,match=second_sku):
        ledger.record_public_cards([(first_target,first_reading),
                                    (second_target,second_reading | {'published_name':title})])
    assert not ledger.path.exists()

    batch = [(first_target,first_reading),(second_target,second_reading)]
    assert [row['inserted'] for row in ledger.record_public_cards(batch)] == [True,True]
    assert [row['inserted'] for row in ledger.record_public_cards(batch)] == [False,False]
    assert [item.nutrition.kcal for item in ledger.apply_offers([first,second])] == [350,355]


def test_manufacturer_nutrition_requires_current_variant_photo_and_exposes_retailer_conflict(tmp_path):
    from grocery.lenta_category_fields import category_field_coverage
    from grocery.lenta_nutrition import MANUFACTURER_CARD_SCOPE

    title = 'Крупа гречневая, 500 г'
    original = listed_offer().model_copy(update={
        'name':title,'amount':500.0,'amount_unit':'g','price_basis':'package','metrics':{}})
    attach_photo(original,SKU,title,[IMAGE],original.observed_at)
    target = offer_target(original)
    proof = store_photo(tmp_path,original)
    ledger = LentaNutritionEvidence(tmp_path)
    card = {'variant_name':title,'source_url':'https://example.com/products/buckwheat/',
            'basis_source_url':'https://example.com/pack/buckwheat.png','read_at':proof['checked_at'],
            'photo_url':IMAGE,'photo_sha256':proof['sha256'],'values':PICTURED}
    other_url = IMAGE.replace('package.png','replacement.png')
    with pytest.raises(ValueError,match='Фотография упаковки'):
        ledger.record_manufacturer_card(replace(target,images=(other_url,)),card)
    with pytest.raises(ValueError,match='публичный URL'):
        ledger.record_manufacturer_card(target,card | {'basis_source_url':None})
    assert ledger.record_manufacturer_card(target,card)['inserted']
    assert not ledger.record_manufacturer_card(target,card)['inserted']
    enriched, = ledger.apply_offers([original])
    assert enriched.nutrition == Nutrition(**PICTURED)
    assert verified_label_origin(enriched)['scope'] == MANUFACTURER_CARD_SCOPE
    changed = enriched.model_copy(deep=True)
    attach_photo(changed,SKU,title,[other_url],original.observed_at)
    revoked, = ledger.apply_offers([changed])
    assert revoked.nutrition == Nutrition() and verified_label_origin(revoked) is None

    row = {'key':'category','store':STORE.model_dump(),'ids':[SKU],'starts_at_zero':True,'total':1,
           'last_observed_at':datetime.fromisoformat(original.observed_at).timestamp(),
           'variant_anchors':{SKU:{'exact_name':True,'name':title,'price_basis':'package','images':[IMAGE]}}}
    summary = category_field_coverage(tmp_path,[row],datetime.now(timezone.utc).timestamp())['category']
    assert summary['lenta_manufacturer_catalog_nutrition'] == {'confirmed':1,'total':1}
    assert summary['catalog_field_coverage']['nutrition']['confirmed'] == 0

    ledger.record_public_card(target,published(PICTURED | {'kcal':328}) | {'published_name':title})
    conflict, = ledger.apply_offers([enriched])
    assert conflict.nutrition == Nutrition() and verified_label_origin(conflict) is None
    evidence = conflict.metrics['nutrition_evidence']
    assert evidence['state'] == 'conflicting' and evidence['different_fields'] == ['kcal']
    assert [card['values']['kcal'] for card in evidence['published_cards']] == [328,350]
    assert conflict.price_rub == original.price_rub and conflict.observed_at == original.observed_at
    summary = category_field_coverage(tmp_path,[row],datetime.now(timezone.utc).timestamp())['category']
    assert summary['lenta_manufacturer_catalog_nutrition']['confirmed'] == 0
    assert summary['lenta_nutrition_sources']['conflicts'] == 1


def test_matching_branch_card_can_reuse_label_and_conflict_until_photo_changes(tmp_path):
    from grocery.lenta_category_fields import category_field_coverage
    from tests.test_lenta_photos import exact_card

    original = listed_offer()
    peer_store = STORE.model_copy(update={'id':'327'})
    peer = listed_offer(store=peer_store).model_copy(update={'price_rub':85.0})
    assert peer.price_rub != original.price_rub
    proof = store_photo(tmp_path,original)
    ledger = LentaNutritionEvidence(tmp_path)
    sample = (STORE.id,SKU,IMAGE,proof['sha256'],PICTURED)
    ledger.record_agreement(*sample,[published(PICTURED)])
    assert ledger.apply_offers([peer]) == [peer]

    store = LentaPhotos(tmp_path)
    target = offer_target(peer)
    store.record_category_card(target,exact_card(store=peer_store),datetime.now(timezone.utc).isoformat())
    confirmed, = ledger.apply_offers([peer])
    assert confirmed.nutrition == Nutrition(**PICTURED)
    assert confirmed.price_rub == peer.price_rub and confirmed.observed_at == peer.observed_at
    assert confirmed.stock == peer.stock and confirmed.stock_observed_at == peer.stock_observed_at

    ledger.record(*sample,[published(PICTURED | {'kcal':325})])
    conflict, = ledger.apply_offers([confirmed])
    assert conflict.nutrition == Nutrition()
    assert conflict.metrics['nutrition_evidence']['different_fields'] == ['kcal']
    recipient_category = {'key':'recipient','store':peer_store.model_dump(),'ids':[SKU],
                          'starts_at_zero':True,'total':1,'last_observed_at':target.listing_time,
                          'variant_anchors':{SKU:{'exact_name':True,'name':TITLE,'price_basis':'kg','images':[IMAGE]}}}
    summary = category_field_coverage(tmp_path,[recipient_category],datetime.now(timezone.utc).timestamp())['recipient']
    assert summary['lenta_nutrition_sources']['conflicts'] == 1

    newer_listing = listed_offer(store=peer_store,stamp=datetime.now(timezone.utc).isoformat())
    assert ledger.apply_offers([newer_listing]) == [newer_listing]
    store_photo(tmp_path,peer,content=png(bytes((0,0,0,0))))
    revoked, = ledger.apply_offers([conflict])
    assert revoked.nutrition == Nutrition() and 'nutrition_evidence' not in revoked.metrics
