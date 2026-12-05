import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import CatalogQueue
from grocery.dixy_progress import ANCHOR_SCOPE


STORE = {"id": "1604", "name": "Дикси", "address": "Москва, Контрольная улица, д. 2",
         "latitude": 55.75, "longitude": 37.6}
CHANNEL = "dixy_http_store"
QUERY = "творог"
SKU = "2000100100"
BATCH_ID = "legacy-dixy-window"


@pytest.fixture
def legacy_depth():
    observed = datetime.now(timezone.utc) - timedelta(minutes=5)
    stamp = observed.isoformat()
    url = f"https://dixy.ru/product/tvorog-test-{SKU}/"
    card = {"sku": SKU, "product_id": "990001", "exact_name": "Творог 180 г", "url": url,
            "store_id": STORE["id"], "store_address": STORE["address"], "observed_at": stamp,
            "website_buyable": True, "nutrition": {"basis": "100g", "kcal": 105, "protein": 17, "fat": 1, "carbs": 3},
            "photo_candidates": ["https://dixy.ru/upload/iblock/test/curd.png"]}
    price = {"id": card["product_id"], "name": card["exact_name"], "url": url, "price_rub": 74.99,
             "price_basis": "package", "price_audience": "public", "price_context_method": "dixy_http_address_card",
             "sales_channel": "direct", "observed_at": stamp}
    return {"source": "dixy", "store": STORE.copy(), "channel": CHANNEL, "query": QUERY, "ids": [SKU],
            "scope": ANCHOR_SCOPE, "total": 1, "observed_at": observed.timestamp(), "complete": True,
            "sku_categories": {SKU: ["24"]}, "sku_prices": {SKU: price}, "sku_card_observations": {SKU: card}}


def save_legacy_batch(queue, depth, *, acknowledged, batch_id=BATCH_ID):
    with closing(sqlite3.connect(queue.path)) as db, db:
        queue._commit_batch(db, batch_id, depth["observed_at"], depth=depth)
    if acknowledged:
        queue.acknowledge_batch(batch_id, "depth")


def persisted(progress):
    return progress.saved_pass("dixy", STORE["id"], CHANNEL, QUERY)


@pytest.mark.parametrize("stage", ["acknowledged", "pending-applied", "pending-unapplied"])
def test_dixy_category_recovery_is_idempotent_for_committed_legacy_depth(tmp_path, legacy_depth, stage):
    queue, progress = CatalogQueue(tmp_path), CatalogProgress(tmp_path)
    if stage != "pending-unapplied":
        progress.record(**legacy_depth, batch_id=BATCH_ID)
        original = persisted(progress)
        assert "category_id" not in original["sku_card_observations"][SKU]
    else:
        reference = tmp_path / "before-recovery"
        reference.mkdir()
        baseline = CatalogProgress(reference)
        baseline.record(**legacy_depth, batch_id=BATCH_ID)
        original = persisted(baseline)
        assert persisted(progress) is None

    committed = deepcopy(legacy_depth)
    if stage == "acknowledged":
        committed["store"]["opening_hours"] = "08:00–23:00"
    save_legacy_batch(queue, committed, acknowledged=stage == "acknowledged")
    queue.project_depth()

    expected = deepcopy(original)
    expected["sku_card_observations"][SKU]["category_id"] = "24"
    assert persisted(progress) == expected
    assert queue.batches(pending="depth") == []
    assert queue.batches()[0]["depth"] == committed
    branch, = progress.dixy_branch_coverage(STORE["id"])
    category, = branch["published_categories"]
    assert category["category_id"] == "24"
    assert category["catalog_field_coverage"]["exact_name"] == {"confirmed": 1, "total": 1}
    assert category["dated_price_last_24h"] == {"confirmed": 1, "total": 1}

    CatalogQueue(tmp_path).project_depth()
    assert persisted(progress) == expected
    assert progress.dixy_branch_coverage(STORE["id"]) == [branch]


@pytest.mark.parametrize("mismatch", [
    "variant", "card-time", "store-id", "address", "coordinates", "card-address", "channel", "query", "scope",
    "missing-membership", "ambiguous-category", "existing-category", "missing-receipt",
])
def test_dixy_category_recovery_refuses_unbound_legacy_membership(tmp_path, legacy_depth, mismatch):
    queue, progress = CatalogQueue(tmp_path), CatalogProgress(tmp_path)
    archived = deepcopy(legacy_depth)
    current = deepcopy(legacy_depth)
    card = current["sku_card_observations"][SKU]
    if mismatch == "variant":
        card["exact_name"] = "Творог 250 г"
        current["sku_prices"][SKU]["name"] = card["exact_name"]
    elif mismatch == "card-time":
        previous = datetime.fromisoformat(card["observed_at"]) - timedelta(seconds=1)
        card["observed_at"] = previous.isoformat()
    elif mismatch == "store-id":
        archived["store"]["id"] = archived["sku_card_observations"][SKU]["store_id"] = "1291"
    elif mismatch == "address":
        archived["store"]["address"] = archived["sku_card_observations"][SKU]["store_address"] = "Москва, д. 99"
    elif mismatch == "coordinates":
        archived["store"]["latitude"] = 55.8
    elif mismatch == "card-address":
        archived["sku_card_observations"][SKU]["store_address"] = "Москва, д. 99"
    elif mismatch == "channel":
        archived["channel"] = "dixy_web_store"
    elif mismatch == "query":
        archived["query"] = "сырники"
    elif mismatch == "scope":
        archived["scope"] = "published_promotions"
    elif mismatch == "missing-membership":
        archived["ids"] = ["2000100101"]
    elif mismatch == "ambiguous-category":
        archived["sku_categories"][SKU] = ["24", "39"]
    elif mismatch == "existing-category":
        card["category_id"] = "39"
    progress.record(**current, batch_id="other-receipt" if mismatch == "missing-receipt" else BATCH_ID)
    original = persisted(progress)
    save_legacy_batch(queue, archived, acknowledged=True)

    queue.project_depth()

    assert persisted(progress) == original
    branch, = progress.dixy_branch_coverage(STORE["id"])
    expected = ["39"] if mismatch == "existing-category" else []
    assert [entry["category_id"] for entry in branch["published_categories"]] == expected


def test_dixy_category_recovery_continues_after_projection_batch_limit(tmp_path, legacy_depth):
    queue, progress = CatalogQueue(tmp_path), CatalogProgress(tmp_path)
    first = legacy_depth | {"total": 2, "next_offset": 1, "complete": False}
    another = "2000100101"
    url = f"https://dixy.ru/product/tvorog-test-{another}/"
    tail_card = legacy_depth["sku_card_observations"][SKU] | {"sku": another, "product_id": "990002", "url": url}
    tail_price = legacy_depth["sku_prices"][SKU] | {"id": "990002", "url": url}
    tail = legacy_depth | {"total": 2, "offset": 1, "ids": [another], "sku_categories": {another: ["39"]},
                           "sku_prices": {another: tail_price}, "sku_card_observations": {another: tail_card}}
    save_legacy_batch(queue, first, acknowledged=False)
    save_legacy_batch(queue, tail, acknowledged=False, batch_id="legacy-dixy-tail")

    queue.project_depth(limit=1)
    assert persisted(progress)["ids"] == [SKU]
    assert [batch["id"] for batch in queue.batches(pending="depth")] == ["legacy-dixy-tail"]

    CatalogQueue(tmp_path).project_depth(limit=1)
    current = persisted(progress)
    categories = {key: value["category_id"] for key, value in current["sku_card_observations"].items()}
    assert categories == {SKU: "24", another: "39"}
    assert current["complete"] is True and current["pages"] == 2
    assert queue.batches(pending="depth") == []


def test_dixy_category_recovery_refuses_conflicting_committed_memberships(tmp_path, legacy_depth):
    queue, progress = CatalogQueue(tmp_path), CatalogProgress(tmp_path)
    competing = legacy_depth | {"sku_categories": {SKU: ["39"]}}
    progress.record(**legacy_depth, batch_id=BATCH_ID)
    progress.record(**competing, batch_id="conflicting-legacy-window")
    original = persisted(progress)
    save_legacy_batch(queue, legacy_depth, acknowledged=True)
    save_legacy_batch(queue, competing, acknowledged=True, batch_id="conflicting-legacy-window")

    queue.project_depth()

    assert persisted(progress) == original
