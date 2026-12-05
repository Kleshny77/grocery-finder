from datetime import datetime, timedelta, timezone

import pytest

from grocery.globus_label_store import LABEL_SCOPE, LABEL_SOURCE_URL
from grocery.globus_package_labels import effective_package_nutrition, package_evidence, resolved_package_label
from grocery.ranking import normalized_address


SKU = "000000000000124173_ST"
NAME = "Фигура шоколадная Kinder Дед Мороз, 55г"
PATH = "/products/figura-shokoladnaya-kinder-ded-moroz-55g-124173_ST/"
FRONT = "https://image.globus.ru/mobile/81/86/4568186.jpg"
LABEL = "https://image.globus.ru/mobile/82/87/4568287.jpg"
BARCODE = "80310334"
NATIVE = {"basis": "100g", "kcal": 579, "protein": 8.8, "fat": 36.2}
PICTURED = NATIVE | {"carbs": 53.9}


@pytest.fixture
def saved_label():
    clock = datetime.now(timezone.utc)
    pdp_at = (clock - timedelta(minutes=3)).isoformat()
    checked_at = (clock - timedelta(minutes=2)).isoformat()
    store = {"id": "5102", "address": "Москва, Рождественка, д. 6/9/20, стр. 1"}
    anchor = {"sku": SKU, "name": NAME, "product_path": PATH, "photo_url": FRONT}
    package = {"sku": SKU, "name": NAME, "product_path": PATH, "store_id": store["id"],
               "store_address": normalized_address(store["address"]), "package_g": 55,
               "barcode": BARCODE, "retailer_barcodes": [BARCODE], "retailer_images": [FRONT, LABEL],
               "listing_preview_url": anchor["photo_url"],
               "pdp_observed_at": pdp_at, "nutrition": dict(PICTURED),
               "photo": {"state": "working", "url": LABEL, "mime": "image/jpeg", "sha256": "a" * 64,
                         "checked_at": checked_at}}
    detail = {"source": "globus", "sales_channel": "direct", "scope": LABEL_SCOPE, "source_url": LABEL_SOURCE_URL,
              "status": "observed", "selected_store_id": store["id"], "selected_store_verified": True,
              "sku": SKU, "name": NAME, "product_path": PATH, "returned_sku": SKU,
              "returned_name": NAME, "returned_product_path": PATH,
              "observed_at": pdp_at, "context_checked_at": checked_at,
              "nutrition": dict(NATIVE), "package_label": package}
    return detail, anchor, store, clock


def test_globus_package_label_completes_matching_partial_pdp_without_rewriting_it(saved_label):
    detail, anchor, store, clock = saved_label
    original = dict(detail["nutrition"])
    proof = package_evidence(detail, anchor, store, clock.timestamp())
    assert proof is not None
    assert proof["barcode"] == BARCODE and proof["package_g"] == 55
    assert proof["listing_preview_url"] == FRONT
    assert proof["photo"] == detail["package_label"]["photo"]
    assert proof["pdp_observed_at"] == detail["observed_at"]
    assert effective_package_nutrition(detail, proof) == PICTURED
    assert effective_package_nutrition(detail, None) == NATIVE
    assert detail["nutrition"] == original and "carbs" not in detail["nutrition"]


@pytest.mark.parametrize("changes", [
    {"store_id": "5017"},
    {"store_address": "москвадругойдом22"},
    {"sku": "000000000000765497_ST"},
    {"name": NAME.replace("55г", "110г")},
    {"product_path": PATH.replace("55g", "110g")},
    {"package_g": 110},
    {"barcode": "4601296004480"},
    {"barcode": "80310335", "retailer_barcodes": ["80310335"]},
    {"retailer_images": [FRONT]},
    {"retailer_images": [LABEL]},
    {"nutrition": NATIVE},
])
def test_globus_package_label_rejects_mismatched_pack_or_incomplete_reading(saved_label, changes):
    detail, anchor, store, clock = saved_label
    detail["package_label"].update(changes)
    assert package_evidence(detail, anchor, store, clock.timestamp()) is None


@pytest.mark.parametrize("changes", [
    {"state": "not_found"},
    {"sha256": "broken"},
    {"mime": "text/html"},
    {"url": "https://example.test/label.jpg"},
])
def test_globus_package_label_rejects_unverified_photo(saved_label, changes):
    detail, anchor, store, clock = saved_label
    photo = detail["package_label"]["photo"]
    photo.update(changes)
    detail["package_label"]["retailer_images"] = [FRONT, photo["url"]]
    assert package_evidence(detail, anchor, store, clock.timestamp()) is None


def test_globus_package_label_rejects_stale_or_future_proof(saved_label):
    detail, anchor, store, clock = saved_label
    assert package_evidence(detail, anchor, store, (clock + timedelta(hours=25)).timestamp()) is None
    detail["package_label"]["photo"]["checked_at"] = (clock + timedelta(minutes=1)).isoformat()
    assert package_evidence(detail, anchor, store, clock.timestamp()) is None


def test_globus_package_label_rejects_changed_listing_preview(saved_label):
    detail, anchor, store, clock = saved_label
    new_preview = "https://image.globus.ru/mobile/82/88/4568288.jpg"
    detail["package_label"]["retailer_images"].append(new_preview)
    assert package_evidence(detail, anchor, store, clock.timestamp()) is not None
    assert package_evidence(detail, anchor | {"photo_url": new_preview}, store, clock.timestamp()) is None


def test_globus_package_label_uses_still_current_alternative_after_primary_expires(saved_label):
    detail, anchor, store, clock = saved_label
    alternative_at = (clock - timedelta(minutes=1)).isoformat()
    alternative_url = "https://image.globus.ru/mobile/82/88/4568288.jpg"
    primary = detail["package_label"]
    alternative = primary | {
        "pdp_observed_at": alternative_at, "retailer_images": [FRONT, alternative_url],
        "photo": primary["photo"] | {"url": alternative_url, "sha256": "b" * 64, "checked_at": alternative_at},
        "nutrition": PICTURED | {"carbs": 54.1},
    }
    detail["package_label_alternatives"] = [alternative]
    proof, nutrition = resolved_package_label(detail, anchor, store, clock.timestamp())
    assert proof is not None and nutrition is None

    after_primary_expiry = (clock + timedelta(hours=23, minutes=58)).timestamp()
    assert package_evidence(detail, anchor, store, after_primary_expiry) is None
    proof, nutrition = resolved_package_label(detail, anchor, store, after_primary_expiry)
    assert proof is not None and proof["photo"] == alternative["photo"]
    assert nutrition == alternative["nutrition"]


def test_globus_package_label_keeps_valid_conflicting_evidence_without_resolving_it(saved_label):
    detail, anchor, store, clock = saved_label
    detail["nutrition"] = NATIVE | {"fat": 37}
    proof = package_evidence(detail, anchor, store, clock.timestamp())
    assert proof is not None
    assert effective_package_nutrition(detail, proof) is None
    assert effective_package_nutrition(detail, None) == detail["nutrition"]
    assert detail["package_label"]["nutrition"] == PICTURED


def test_globus_package_label_does_not_use_package_data_from_an_unverified_pdp(saved_label):
    detail, anchor, store, clock = saved_label
    for changes in ({"selected_store_verified": False}, {"selected_store_id": "5017"},
                    {"returned_sku": "000000000000765497_ST"}, {"returned_name": NAME.replace("55г", "110г")}):
        assert package_evidence(detail | changes, anchor, store, clock.timestamp()) is None
