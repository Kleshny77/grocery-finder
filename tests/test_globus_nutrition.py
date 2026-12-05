from copy import deepcopy
from datetime import datetime, timedelta, timezone
from itertools import count

import httpx
import pytest

from grocery import globus_nutrition as labels
from grocery.budget import Budget, consume, current_budget
from grocery.catalog_progress import CatalogProgress
from grocery.providers import Globus


CATEGORY = "/catalog/fixture-117/"
CATEGORY_STAMP = "2026-12-03T01:18:01Z"
ENERGY = {"energy": "391", "protein": "5.3", "fat": "2.8", "carbohydrate": "83"}


def category_seed(size=9):
    products = [{"sku": f"{743914 + index:018d}_ST", "name": f"Какао контрольный {index}, 480г",
                 "seller_variant": "480г", "product_path": f"/products/kakao-480g-{743914 + index}_ST/",
                 "ordinary_price_rub": 109.90, "display_price_rub": 99.90,
                 "display_price_requires_loyalty": True}
                for index in range(size)]
    if size > 1:
        products[1].pop("ordinary_price_rub")
        products[1]["price_conditions_unverified"] = True
    return {"source": "globus", "scope": "selected_store_category", "store_id": "5017",
            "source_url": Globus.base + "catalog:product-list", "selected_context_verified": True,
            "store_name": "Глобус контрольный", "store_address": "Контрольная улица, 1",
            "store_format": "hypermarket", "published_category_read_complete": True,
            "request": {"url": CATEGORY, "category_id": 117, "sort": "default",
                        "include": ["category", "products"], "is_tag": False, "is_edlp": False},
            "pages": [{"observed_at": CATEGORY_STAMP, "category_name": "Контрольная категория",
                       "pagination": {"page": 1, "per_page": 40, "total": size,
                                      "total_page": 1 if size else 0}, "products": products}]}


class LabelTransport:
    def __init__(self, seed, *, mutate=None, failure=None, status=403, wrong_context=None, runtime=None):
        self.seed, self.mutate, self.failure, self.status = seed, mutate, failure, status
        self.wrong_context, self.runtime = wrong_context, runtime
        self.calls, self.skus, self.app_ids = [], [], set()
        self.selected, self.post_checks = False, 0
        self.products = {row["sku"]: row for row in seed["pages"][0]["products"]}

    def fail(self, stage, url):
        if self.failure == stage:
            request = httpx.Request("POST" if stage.startswith("detail") else "GET", url)
            response = httpx.Response(self.status, request=request, headers={"Retry-After": "120"})
            raise httpx.HTTPStatusError("fixture refusal", request=request, response=response)

    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        consume()
        assert url.startswith(Globus.base)
        route = url.removeprefix(Globus.base)
        assert headers.get("X-App-Id") and not any(key.lower() == "authorization" for key in headers)
        self.app_ids.add(headers["X-App-Id"])
        self.calls.append((route, method, deepcopy(json)))
        if route == "directories/stores":
            assert method == "GET" and kwargs["follow_redirects"] is False
            return {"data": {"stores": [{"id": 5017, "name": "Глобус контрольный",
                                          "full_addr": "Контрольная улица, 1"}]}}
        if route == "context":
            if method == "PATCH":
                assert kwargs["follow_redirects"] is False
                assert json == {"context": {"purchase_method": 1, "store_id": 5017}}
                self.selected = True
                return {"data": {}}
            assert method == "GET"
            if self.skus:
                self.post_checks += 1
                self.fail(f"post:{self.post_checks}", url)
            return {"data": {"context": {"user_uuid": None, "purchase_method": 1,
                "store_id": 5102 if self.post_checks == self.wrong_context else 5017}}}
        assert route == "catalog/pdp" and method == "POST" and self.selected
        assert kwargs["follow_redirects"] is False
        sku = json["id"]
        expected = self.products[sku]
        assert json == {"id": sku, "url": expected["product_path"]}
        self.skus.append(sku)
        self.fail(f"detail:{len(self.skus)}", url)
        product = {"id": sku, "name": expected["name"], "url": expected["product_path"],
                   "food_energy": deepcopy(ENERGY), "price": 1, "order_price": 2,
                   "quantity": 0, "quantity_max": 999, "active": False,
                   "buyer": "private-fixture-sentinel"}
        if self.mutate:
            self.mutate(len(self.skus), product)
        return {"data": {"product": product}}


def test_native_decimal_strings_and_explicit_zero_are_not_scaled_or_dropped():
    result = labels.parse_nutrition({"food_energy": ENERGY})
    assert (result.basis, result.kcal, result.protein, result.fat, result.carbs) == ("100g", 391, 5.3, 2.8, 83)
    assert result.fiber is None
    zero = labels.parse_nutrition({"food_energy": dict.fromkeys(ENERGY, "0") | {"fiber": "99"}})
    assert (zero.kcal, zero.protein, zero.fat, zero.carbs, zero.fiber) == (0, 0, 0, 0, None)
    partial = labels.parse_nutrition({"food_energy": {"energy": "0", "protein": None, "fat": True, "carbohydrate": ""}})
    assert partial.kcal == 0 and partial.protein is None and partial.fat is None and partial.carbs is None
    comma = labels.parse_nutrition({"food_energy": {"protein": "5,3", "fat": 0}})
    assert comma.protein == 5.3 and comma.fat == 0


@pytest.mark.parametrize("value", [None, [], True, {}, {"energy": None},
    dict.fromkeys(ENERGY, False), dict.fromkeys(ENERGY, ""), dict.fromkeys(ENERGY, "-"),
    dict.fromkeys(ENERGY, "391 ккал"), dict.fromkeys(ENERGY, -1),
    dict.fromkeys(ENERGY, float("nan")), dict.fromkeys(ENERGY, float("inf"))])
def test_missing_boolean_or_malformed_nutrients_do_not_invent_a_label(value):
    assert labels.parse_nutrition({"food_energy": value}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("carbohydrate", ["78-83", "83"], ids=["all-ranges", "ranges-and-scalar"])
async def test_published_ranges_are_complete_labels_without_invented_scalar_values(carbohydrate):
    energy = {"energy": "379-388", "protein": "4.5-6.0", "fat": "3.2-3.6", "carbohydrate": carbohydrate}
    seed = category_seed(1)
    transport = LabelTransport(seed, mutate=lambda _index, product: product.update(food_energy=energy))
    result = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=6)
    nutrition = result["attempts"][0]["nutrition"]
    expected = {"kcal": [379.0, 388.0], "protein": [4.5, 6.0], "fat": [3.2, 3.6]}
    if carbohydrate == "78-83":
        expected["carbs"] = [78.0, 83.0]
    else:
        assert nutrition["carbs"] == 83
    assert nutrition["basis"] == "100g" and nutrition["ranges"] == expected
    assert all(field not in nutrition for field in expected)
    assert result["complete_labels_with_ranges"] == 1
    assert result["catalog_field_coverage"]["nutrition"] == {"confirmed": 1, "total": 1, "bases": {"100g": 1, "100ml": 0}}
    offline = LabelTransport(seed)
    resumed = await labels.inspect_labels(offline, "5017", CATEGORY, seed=seed, previous=result)
    assert resumed["attempts"] == result["attempts"] and resumed["request_budget"]["used"] == 0
    assert not offline.calls
    for bounds in ([388.0, 379.0], [-1.0, 388.0]):
        tampered = deepcopy(result)
        tampered["attempts"][0]["nutrition"]["ranges"]["kcal"] = bounds
        with pytest.raises(ValueError):
            await labels.inspect_labels(offline, "5017", CATEGORY, seed=seed, previous=tampered)
        assert not offline.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["388-379", "-379-388", "379--388", "-1"])
async def test_reversed_or_negative_range_does_not_count_as_a_complete_label(value):
    seed = category_seed(1)
    energy = ENERGY | {"energy": value}
    transport = LabelTransport(seed, mutate=lambda _index, product: product.update(food_energy=energy))
    result = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=6)
    nutrition = result["attempts"][0]["nutrition"]
    assert "kcal" not in nutrition and "kcal" not in nutrition["ranges"]
    assert result["label_values_observed"] == 1 and result["complete_labels_with_ranges"] == 0
    assert result["catalog_field_coverage"]["nutrition"]["confirmed"] == 0
    assert labels.parse_nutrition({"food_energy": dict.fromkeys(ENERGY, value)}) is None


@pytest.mark.asyncio
async def test_two_confirmed_groups_resume_without_rereading_or_overwriting_catalog_progress(tmp_path, monkeypatch):
    ticks = count()
    clock = datetime(2026, 12, 4, tzinfo=timezone.utc)
    monkeypatch.setattr(labels, "now", lambda: (clock + timedelta(seconds=next(ticks))).isoformat())
    seed = category_seed()
    original = deepcopy(seed)
    skus = list(LabelTransport(seed).products)
    progress = CatalogProgress(tmp_path)
    progress.record("globus", {"id": "5017", "name": seed["store_name"], "address": seed["store_address"]},
                    "direct", "контроль", skus, total=9, complete=True, observed_at=clock.timestamp())
    before_progress = progress.path.read_bytes()
    transport = LabelTransport(seed, runtime=tmp_path)
    outer = Budget(99)
    token = current_budget.set(outer)
    try:
        first = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=14)
        assert current_budget.get() is outer and outer.used == 0
    finally:
        current_budget.reset(token)
    assert first["request_budget"] == {"used": 14, "limit": 14}
    assert first["pending_skus"] == 1 and len(first["attempts"]) == 8
    assert transport.skus == skus[:8] and transport.post_checks == 2 and len(transport.app_ids) == 1
    assert first["attempts"][0]["context_checked_at"] == first["attempts"][3]["context_checked_at"]
    assert first["attempts"][3]["context_checked_at"] < first["attempts"][4]["observed_at"]
    assert all(row["category_observed_at"] == CATEGORY_STAMP for row in first["attempts"])
    first_snapshot = deepcopy(first)
    reopened = LabelTransport(seed, runtime=tmp_path)
    done = await labels.inspect_labels(reopened, "5017", CATEGORY, seed=seed, previous=first, max_requests=6)
    assert done["status"] == "observed" and done["request_budget"] == {"used": 6, "limit": 6}
    assert reopened.skus == skus[8:] and reopened.app_ids.isdisjoint(transport.app_ids)
    assert done["attempts"][:8] == first["attempts"] and first == first_snapshot
    assert done["catalog_field_coverage"]["nutrition"] == {"confirmed": 9, "total": 9, "bases": {"100g": 9, "100ml": 0}}
    assert done["catalog_field_coverage"]["price"] == {"confirmed": 8, "total": 9}
    assert done["catalog_field_coverage"]["availability"] == {"confirmed": 0, "total": 9}
    assert not done["physical_shelf_verified"] and "private-fixture-sentinel" not in str(done)
    assert all(not {"price", "price_rub", "quantity", "stock", "availability"}.intersection(row) for row in done["attempts"])
    offline = LabelTransport(seed)
    replay = await labels.inspect_labels(offline, "5017", CATEGORY, seed=seed, previous=done)
    assert replay["attempts"] == done["attempts"] and replay["request_budget"]["used"] == 0 and not offline.calls
    assert seed == original and progress.path.read_bytes() == before_progress and current_budget.get() is None


@pytest.mark.asyncio
async def test_assorted_label_is_unresolved_even_when_the_legacy_card_lists_all_nutrients():
    seed = category_seed(1)
    row = seed["pages"][0]["products"][0]
    row["name"] = "Кофе чёрный, в ассортименте, 200мл"
    result = await labels.inspect_labels(LabelTransport(seed), "5017", CATEGORY, seed=seed, max_requests=6)
    saved, = result["attempts"]
    assert saved["status"] == "variant_unresolved" and "nutrition" not in saved
    assert result["unresolved_variant_skus"] == [row["sku"]]
    assert result["catalog_field_coverage"]["exact_name"] == {"confirmed": 0, "total": 1}
    legacy = deepcopy(result)
    legacy["attempts"][0].update(status="observed", nutrition={"basis": "100g", "kcal": 2,
                                                             "protein": 0, "fat": 0, "carbs": 0})
    offline = LabelTransport(seed)
    repeated = await labels.inspect_labels(offline, "5017", CATEGORY, seed=seed, previous=legacy)
    assert not offline.calls and repeated["attempts"] == legacy["attempts"]
    assert repeated["catalog_field_coverage"]["nutrition"]["confirmed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"id": "743914_ST"}, {"id": "000000000000743914_KG"},
    {"name": "Какао контрольный 0, 240г"}, {"url": "/products/another-743914_ST/"},
    {"url": "https://example.com/products/kakao-480g-743914_ST/"},
])
async def test_pdp_must_match_full_sku_name_and_canonical_product_path(change):
    seed = category_seed(1)
    transport = LabelTransport(seed, mutate=lambda _index, product: product.update(change))
    result = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=6)
    assert result["attempts"][0]["status"] == "identity_unverified"
    assert "nutrition" not in result["attempts"][0] and result["label_values_observed"] == 0
    assert result["catalog_field_coverage"]["nutrition"]["confirmed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("name,returned_name", [
    ("Камбала жареная 150-400г", "Камбала жареная, 150-400г"),
    ("Цыплёнок табака 0,95-1,25кг", "Цыплёнок табака, 0,95-1,25кг"),
])
async def test_package_separator_preserves_decimal_range_and_original_returned_name(name, returned_name):
    seed = category_seed(1)
    seed["pages"][0]["products"][0]["name"] = name
    transport = LabelTransport(seed, mutate=lambda _index, product: product.update(name=returned_name))
    result = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=6)
    attempt, = result["attempts"]
    assert attempt["status"] == "observed" and attempt["name"] == name
    assert attempt["returned_name"] == returned_name
    offline = LabelTransport(seed)
    resumed = await labels.inspect_labels(offline, "5017", CATEGORY, seed=seed, previous=result)
    assert resumed["attempts"] == result["attempts"] and resumed["request_budget"]["used"] == 0
    assert not offline.calls
    tampered = deepcopy(result)
    tampered["attempts"][0]["returned_name"] = returned_name.replace(", ", " с чесноком, ", 1)
    with pytest.raises(ValueError, match="globus_label_resume_unverified"):
        await labels.inspect_labels(offline, "5017", CATEGORY, seed=seed, previous=tampered)
    assert not offline.calls


@pytest.mark.parametrize("name,returned_name,change", [
    ("Камбала жареная 150-400г", "Камбала жареная, 150-450г", {}),
    ("Цыплёнок табака 0,95-1,25кг", "Цыплёнок табака, 0,95-1,35кг", {}),
    ("Цыплёнок табака 0,95-1,25кг", "Цыплёнок табака, 0.95-1.25кг", {}),
    ("Камбала жареная 150-400г", "Камбала жареная с чесноком, 150-400г", {}),
    ("Камбала жареная 150-400г", "Камбала жареная, 150-400г", {"id": "000000000000743915_ST"}),
    ("Камбала жареная 150-400г", "Камбала жареная, 150-400г", {"url": "/products/another-743914_ST/"}),
    ("Напиток Глобус Содовая сильногазированный , 0,33л", "Напиток Глобус Содовая сильногазированный, 0,34л", {}),
])
def test_separator_normalization_cannot_change_variant_sku_or_url(name, returned_name, change):
    sku, path = "000000000000743914_ST", "/products/weighted-fixture-743914_ST/"
    product = {"id": sku, "url": path, "name": returned_name, "food_energy": ENERGY} | change
    result = labels.product_label_evidence(product, sku, name, path, CATEGORY_STAMP)
    assert result["status"] == "identity_unverified" and "nutrition" not in result


def test_separator_spacing_matches_the_same_drink_variant():
    sku = "000000000000644368_ST"
    path = "/products/napitok-globus-sodovaya-silnogazirovannyj--033l-644368_ST/"
    listing = "Напиток Глобус Содовая сильногазированный , 0,33л"
    title = "Напиток Глобус Содовая сильногазированный, 0,33л"
    product = {"id": sku, "url": path, "name": title, "food_energy": ENERGY}

    result = labels.product_label_evidence(product, sku, listing, path, CATEGORY_STAMP)

    assert result["status"] == "observed" and result["returned_name"] == title


@pytest.mark.asyncio
@pytest.mark.parametrize("food,status,complete", [
    (None, "label_missing", 0), ({"energy": "391"}, "observed", 0),
    (dict.fromkeys(ENERGY, "0"), "observed", 1),
])
async def test_partial_and_absent_labels_are_distinct_from_complete_zero_label(food, status, complete):
    seed = category_seed(1)
    transport = LabelTransport(seed, mutate=lambda _index, product: product.update(food_energy=food))
    result = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=6)
    assert result["attempts"][0]["status"] == status and result["pending_skus"] == 0
    assert result["catalog_field_coverage"]["nutrition"]["confirmed"] == complete
    assert result["label_results_without_values"] == (status == "label_missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("failure,expected_requests", [("detail:6", 11), ("post:2", 14), ("post:1", 9)])
async def test_refusal_stops_before_checkpoint_and_preserves_only_confirmed_groups(status, failure, expected_requests):
    seed = category_seed()
    transport = LabelTransport(seed, failure=failure, status=status)
    result = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=16)
    accepted = 0 if failure == "post:1" else 4
    assert len(result["attempts"]) == accepted and result["pending_skus"] == 9 - accepted
    assert result["error_code"] == "globus_label_source_unavailable" and result["http_status"] == status
    assert result["retry_after"] == "120" and result["request_budget"]["used"] == expected_requests
    assert len(transport.calls) == expected_requests and current_budget.get() is None
    if accepted:
        snapshot = deepcopy(result)
        reopened = LabelTransport(seed)
        resumed = await labels.inspect_labels(reopened, "5017", CATEGORY, seed=seed, previous=result, max_requests=11)
        assert resumed["pending_skus"] == 0 and resumed["attempts"][:4] == result["attempts"]
        assert reopened.skus == list(reopened.products)[4:] and result == snapshot


@pytest.mark.asyncio
async def test_changed_second_post_context_discards_only_its_staged_labels():
    seed = category_seed()
    transport = LabelTransport(seed, wrong_context=2)
    result = await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, max_requests=16)
    assert result["error_code"] == "globus_context_unverified" and len(result["attempts"]) == 4
    assert len(transport.skus) == 8 and transport.post_checks == 2 and result["pending_skus"] == 5
    assert result["catalog_field_coverage"]["nutrition"]["confirmed"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["seed_store", "seed_name", "seed_path", "seed_stamp", "seed_order",
    "resume_store", "resume_fingerprint", "attempt_sku", "returned_sku", "returned_path",
    "attempt_name", "attempt_stamp", "context_stamp", "nutrition_basis", "nutrition_nonfinite"])
async def test_tampered_seed_or_resume_is_rejected_without_requests(case):
    seed = category_seed()
    previous = await labels.inspect_labels(LabelTransport(seed), "5017", CATEGORY, seed=seed, max_requests=9)
    seed, previous = deepcopy(seed), deepcopy(previous)
    product, attempt = seed["pages"][0]["products"][0], previous["attempts"][0]
    if case == "seed_store": seed["store_id"] = "5102"
    elif case == "seed_name": product["name"] = "Какао другая фасовка, 240г"
    elif case == "seed_path": product["product_path"] = "/products/another-product/"
    elif case == "seed_stamp": seed["pages"][0]["observed_at"] = "2026-12-03T02:18:01Z"
    elif case == "seed_order": seed["pages"][0]["products"].reverse()
    elif case == "resume_store": previous["store_id"] = "5102"
    elif case == "resume_fingerprint": previous["seed_fingerprint"] = "bad"
    elif case == "attempt_sku": attempt["sku"] = "743914_ST"
    elif case == "returned_sku": attempt["returned_sku"] = "743914_ST"
    elif case == "returned_path": attempt["returned_product_path"] = "/products/another-product/"
    elif case == "attempt_name": attempt["name"] = "Какао другая фасовка, 240г"
    elif case == "attempt_stamp": attempt["observed_at"] = "2026-12-02T00:00:00Z"
    elif case == "context_stamp": attempt["context_checked_at"] = "2026-12-02T00:00:00Z"
    elif case == "nutrition_basis": attempt["nutrition"]["basis"] = "100ml"
    elif case == "nutrition_nonfinite": attempt["nutrition"]["kcal"] = float("nan")
    transport = LabelTransport(seed)
    with pytest.raises(ValueError):
        await labels.inspect_labels(transport, "5017", CATEGORY, seed=seed, previous=previous)
    assert not transport.calls
