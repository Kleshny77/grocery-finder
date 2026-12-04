from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from grocery.globus_label_store import GlobusLabels, LABEL_SCOPE, LABEL_SOURCE_URL
from grocery.models import Nutrition, Offer, Store


SKU = "000000000000743914_ST"
TITLE = "Какао-напиток растворимый Хрутка, 480г"
PRODUCT = "/products/kakao-napitok-rastvorimyj-xrutka-480g-743914_ST/"


def stamp(minutes=60):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def attempt(**changes):
    observed = stamp()
    result = {"source": "globus", "sales_channel": "direct", "scope": LABEL_SCOPE,
              "source_url": LABEL_SOURCE_URL, "status": "observed", "selected_store_id": "5017",
              "selected_store_verified": True, "sku": SKU, "returned_sku": SKU,
              "name": TITLE, "product_path": PRODUCT, "returned_product_path": PRODUCT,
              "observed_at": observed, "context_checked_at": observed,
              "nutrition": {"basis": "100g", "kcal": 370.0, "protein": 5.0, "fat": 2.0, "carbs": 80.0}}
    return result | changes


def offer(**changes):
    result = {"source": "globus", "sales_channel": "direct", "id": SKU, "catalog_product_id": SKU,
              "name": TITLE, "url": "https://www.globus.ru" + PRODUCT,
              "price_rub": 389.99, "regular_price_rub": None, "price_condition": "Без карты",
              "price_basis": "package", "amount": 480.0, "amount_unit": "g",
              "observed_at": stamp(5), "stock": 3.0, "availability": "confirmed",
              "stock_observed_at": stamp(4), "stock_evidence": "fixture_branch_response",
              "store": Store(id="5017", name="Глобус", address="Публичный адрес магазина"),
              "store_context_verified": True, "metrics": {"product_photo": {"status": "exact_package"},
                                                            "price_history": {"observations": 2}}}
    return Offer(**(result | changes))


def test_product_label_reuses_exact_identity_without_touching_trade_or_photo_evidence(tmp_path):
    labels = GlobusLabels(tmp_path)
    observation = attempt(nutrition={"basis": "100g", "kcal": 0.0, "protein": 0.0})
    original = deepcopy(observation)
    assert labels.publish([observation]) == 1
    assert observation == original
    row = offer(store=Store(id="5102", name="Глобус Лавка"), store_context_verified=False)
    before = row.model_dump()
    enriched = labels.apply(row)
    assert enriched is not row and row.model_dump() == before
    assert enriched.nutrition.basis == "100g"
    assert enriched.nutrition.kcal == enriched.nutrition.protein == 0
    assert enriched.nutrition.fat is None and enriched.nutrition.fiber is None
    assert enriched.model_dump(exclude={"nutrition", "metrics"}) == row.model_dump(exclude={"nutrition", "metrics"})
    assert enriched.metrics == row.metrics | {"nutrition_observation": {
        "scope": LABEL_SCOPE, "source_url": LABEL_SOURCE_URL,
        "observed_at": observation["observed_at"], "cache_hit": True}}


@pytest.mark.parametrize("changes", [
    {"source": "perekrestok"}, {"sales_channel": "edadeal"},
    {"catalog_product_id": "743914_ST"}, {"catalog_product_id": "000000000000765497_ST"},
    {"name": TITLE.replace("480г", "800г")}, {"name": TITLE.replace("Хрутка", "Другой")},
    {"url": PRODUCT.replace("480g", "800g")}, {"url": "https://unrelated.example" + PRODUCT},
    {"amount": 500.0}, {"amount_unit": "ml"},
    {"nutrition": Nutrition(basis="100g", protein=2)},
    {"nutrition": Nutrition(basis="100ml", protein=2)},
])
def test_label_does_not_replace_another_sku_variant_channel_or_live_nutrition(tmp_path, changes):
    labels = GlobusLabels(tmp_path)
    assert labels.publish([attempt()]) == 1
    row = offer(**changes)
    assert labels.apply(row) is row


def test_identity_cleans_name_and_canonicalizes_only_the_official_path(tmp_path):
    labels = GlobusLabels(tmp_path)
    assert labels.publish([attempt(name="  Какао-напиток  растворимый Хрутка,\n480г  ")]) == 1
    row = offer(name=TITLE.upper(), url=PRODUCT.rstrip("/"))
    assert labels.apply(row).nutrition.protein == 5
    historical = offer(catalog_product_id=None)
    assert labels.apply(historical).nutrition.protein == 5


def test_unresolved_variant_fields_are_hidden_from_saved_offer_projection(tmp_path):
    labels = GlobusLabels(tmp_path)
    name = "Кофе чёрный, в ассортименте, 200мл"
    assert labels.publish([attempt(name=name)]) == 0
    assert not labels.path.exists()
    row = offer(name=name, nutrition=Nutrition(basis="100g", kcal=2),
                metrics={"product_photo": {"status": "exact_package"},
                         "nutrition_observation": {"scope": LABEL_SCOPE}, "sentinel": True})
    previous = row.model_dump()
    visible = labels.apply(row)
    assert visible.nutrition.basis == "unknown" and visible.metrics == {"sentinel": True}
    assert visible.model_dump(exclude={"nutrition", "metrics"}) == row.model_dump(exclude={"nutrition", "metrics"})
    assert row.model_dump() == previous


@pytest.mark.parametrize("changes", [
    {"source": "other"}, {"sales_channel": "partner"}, {"scope": "selected_store_category"},
    {"source_url": LABEL_SOURCE_URL + "?other=1"}, {"status": "label_missing"},
    {"selected_store_verified": 1}, {"selected_store_id": 5017}, {"selected_store_id": "0"},
    {"selected_store_id": "5017/private"}, {"sku": ""}, {"sku": "0"}, {"sku": 743914},
    {"sku": "../743914"}, {"sku": "x" * 49}, {"name": "<span></span>"},
    {"product_path": "https://image.globus.ru" + PRODUCT},
    {"product_path": PRODUCT + "?store=5017"},
    {"product_path": "/products/../private/"},
    {"returned_sku": "000000000000765497_ST"}, {"returned_sku": None},
    {"returned_product_path": PRODUCT.replace("480g", "800g")}, {"returned_product_path": None},
    {"nutrition": {"basis": "unknown", "protein": 5}},
    {"nutrition": {"basis": "100ml", "protein": 5}},
    {"nutrition": {"basis": "100g"}}, {"nutrition": {"basis": "100g", "protein": -1}},
    {"nutrition": {"basis": "100g", "protein": float("inf")}},
    {"nutrition": {"basis": "100g", "protein": float("nan")}},
    {"nutrition": {"basis": "100g", "protein": "5"}},
    {"nutrition": {"basis": "100g", "protein": True}},
])
def test_publish_rejects_unverified_identity_context_or_nutrition_without_creating_db(tmp_path, changes):
    labels = GlobusLabels(tmp_path)
    assert labels.publish([None, "legacy-invalid", attempt(**changes)]) == 0
    assert not labels.path.exists()


@pytest.mark.parametrize("observed,checked", [
    ("2026-01-01T00:00:00", "2026-01-01T00:00:01+00:00"),
    ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01"),
    (None, "2026-01-01T00:00:01+00:00"), ("not-a-date", "not-a-date"),
])
def test_publish_requires_original_aware_timestamps(tmp_path, observed, checked):
    labels = GlobusLabels(tmp_path)
    assert labels.publish([attempt(observed_at=observed, context_checked_at=checked)]) == 0
    assert not labels.path.exists()


def test_publish_rejects_future_context_and_observation_after_context(tmp_path):
    labels = GlobusLabels(tmp_path)
    assert labels.publish([attempt(observed_at=stamp(-60), context_checked_at=stamp(-30)),
                           attempt(observed_at=stamp(10), context_checked_at=stamp(20))]) == 0
    assert not labels.path.exists()


def test_only_newer_observation_changes_cache_and_original_time_is_preserved(tmp_path):
    labels = GlobusLabels(tmp_path)
    first = attempt()
    assert labels.publish([first]) == 1
    altered = deepcopy(first);altered["nutrition"]["protein"] = 99
    assert labels.publish([altered]) == 0
    assert labels.publish([attempt(observed_at=stamp(120), context_checked_at=stamp(110))]) == 0
    newer = stamp(30)
    # Sorting uses UTC rather than the apparent local clock or timezone suffix.
    local = datetime.fromisoformat(newer).astimezone(timezone(timedelta(hours=-5))).isoformat()
    replacement = attempt(observed_at=local, context_checked_at=newer,
                          nutrition={"basis": "100g", "protein": 7.0})
    assert labels.publish([replacement]) == 1
    result = labels.apply(offer())
    assert result.nutrition.protein == 7
    assert result.metrics["nutrition_observation"]["observed_at"] == local
    assert labels.publish([first]) == 0


def test_old_labels_and_missing_cache_do_not_enrich_or_create_files(tmp_path):
    labels = GlobusLabels(tmp_path)
    row = offer()
    assert labels.apply(row) is row and not labels.path.exists()
    old = stamp(31 * 24 * 60)
    assert labels.publish([attempt(observed_at=old, context_checked_at=old)]) == 1
    assert labels.apply(row) is row


def test_corrupt_storage_or_cached_payload_leaves_live_offer_untouched(tmp_path):
    labels = GlobusLabels(tmp_path)
    row = offer()
    assert labels.publish([attempt()]) == 1
    with sqlite3.connect(labels.path) as db:
        db.execute("UPDATE labels SET nutrition=?", (json.dumps({"basis": "100ml", "protein": 3}),))
    assert labels.apply(row) is row
    labels.path.write_text("invalid sqlite data")
    assert labels.apply(row) is row
    assert labels.publish([attempt()]) == 0


def test_cached_future_timestamp_is_not_accepted(tmp_path):
    labels = GlobusLabels(tmp_path)
    assert labels.publish([attempt()]) == 1
    with sqlite3.connect(labels.path) as db:
        db.execute("UPDATE labels SET observed_at=?", (stamp(-60),))
    row = offer()
    assert labels.apply(row) is row


def test_read_batch_is_bounded_read_only_and_preserves_input_order(tmp_path, monkeypatch):
    import grocery.globus_label_store as module
    labels = GlobusLabels(tmp_path)
    observations = []
    rows = []
    for i in range(1, 202):
        sku = f"{i:018}_ST"
        observations.append(attempt(sku=sku, returned_sku=sku))
        rows.append(offer(id=sku, catalog_product_id=sku))
    assert labels.publish(observations) == 201
    rows = [rows[-1], *rows, offer(source="other")]
    before = [row.model_dump() for row in rows]
    connect = sqlite3.connect
    calls = []
    selects = []
    def readonly(path, **kwargs):
        calls.append((path, kwargs))
        db = connect(path, **kwargs)
        db.set_trace_callback(lambda query: selects.append(query) if query.startswith("SELECT") else None)
        return db
    monkeypatch.setattr(module.sqlite3, "connect", readonly)
    result = labels.apply_offers(rows)
    assert len(calls) == 1 and calls[0][0].endswith("?mode=ro") and calls[0][1]["uri"] is True
    assert len(selects) == 2
    assert len(result) == len(rows) and [row.id for row in result] == [row.id for row in rows]
    assert [row.model_dump() for row in rows] == before
    assert all(row.nutrition.protein == 5 for row in result[:-1])
    assert result[-1] is rows[-1]
