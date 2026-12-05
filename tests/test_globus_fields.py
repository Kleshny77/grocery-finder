from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import re
import time

import httpx
import pytest
from PIL import Image

from grocery import globus_catalog, globus_fields, globus_nutrition, product_media
from grocery.budget import BudgetClient, consume
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.globus_label_store import GlobusLabels
from grocery.models import Offer
from tests.test_globus_catalog import PATH
from tests.test_globus_queue import LOCATION, STORE_ID, GlobusQueueTransport, observed_prices, progress, submit
from tests.test_magnolia_category import category_api


TITLE = "Творог 5%, 180 г"
ENERGY = {"energy": 121, "protein": 16, "fat": 0, "carbohydrate": 3}
OTHER_CATEGORY = "/catalog/another-fixture-118/"
OTHER_TITLE = "Другая контрольная категория"
OTHER_STORE = "5102"


def product_path(sku):
    return f"/products/tvorog-{sku}/"


def image_url(sku):
    return f"https://image.globus.ru/mobile/{sku}.png"


class GlobusFieldsTransport(GlobusQueueTransport):
    def __init__(self, total=3, *, wrong_store=False, wrong_package=False, duplicate_photos=False, failed_sku=None):
        super().__init__(total, mutate=self.product_fields)
        self.wrong_store = wrong_store
        self.wrong_package = wrong_package
        self.duplicate_photos = duplicate_photos
        self.failed_sku = failed_sku
        self.pdp_skus = []
        self.images = []

    def product_fields(self, page, data):
        for item in data["products"]["items"]:
            sku = item["id"]
            photo = "10002" if self.duplicate_photos and sku == "10003" else sku
            item.update(url=product_path(sku), preview_image={"url": image_url(photo)})
            if sku == "10001":
                item.update(state_id=2, active=False)
            if sku == "10002":
                item["state_id"] = 1

    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        if url.endswith("/catalog/pdp"):
            consume()
            assert self.selected and headers["X-App-Id"] in self.app_ids
            assert method == "POST" and json["url"] == product_path(json["id"])
            assert kwargs["follow_redirects"] is False
            self.pdp_skus.append(json["id"])
            self.calls.append(("catalog/pdp", method, json))
            if json["id"] == self.failed_sku:
                request = httpx.Request(method, url)
                httpx.Response(502, request=request).raise_for_status()
            return {"data": {"product": {
                "id": json["id"], "name": "Творог 5%, 500 г" if self.wrong_package else TITLE,
                "url": json["url"], "food_energy": ENERGY, "price": 9900, "state_id": 4,
            }}}
        result = await super().json(url, method=method, headers=headers, json=json, **kwargs)
        if self.wrong_store and self.pdp_skus and url.endswith("/context") and method == "GET":
            result["data"]["context"]["store_id"] = 5102
        return result

    def photo(self, request):
        sku = request.url.path.rsplit("/", 1)[-1].removesuffix(".png")
        assert request.method == "GET" and str(request.url) == image_url(sku)
        self.images.append(sku)
        color = 0 if self.duplicate_photos else int(sku) % 256
        image = BytesIO()
        with Image.new("RGB", (4, 4), (color, 16, 32)) as pixels:
            pixels.save(image, format="PNG")
        return httpx.Response(200, content=image.getvalue(), headers={"Content-Type": "image/png"})


@asynccontextmanager
async def local_api(runtime, transport):
    engine = Engine(runtime)
    await engine.transport.http.aclose()
    engine.transport.http = BudgetClient(transport=httpx.MockTransport(transport.photo))
    engine.transport.json = transport.json
    try:
        async with category_api(engine) as api:
            yield engine, api
    finally:
        await engine.transport.close()


async def catalogue(api, engine, *, category=PATH, store_id=STORE_ID):
    registration = await submit(api, requests=6, globus_categories={
        "store_id": store_id, "location": LOCATION, "paths": [category],
    })
    assert registration["status"] == "categories_queued"
    chosen, = registration["categories"]
    queue_id = chosen["queue_id"]
    read = await submit(api, requests=6, queue_id=queue_id)
    assert read["continuation"]["next_position"] is None
    return engine.catalog_queue.get(queue_id)


async def audit(api, row, *, requests, limit, generation=None):
    return await submit(api, requests=requests, queue_id=row["id"], expected_last_attempt=row["last_attempt"],
                        globus_field_limit=limit, globus_field_generation=generation or row["state"]["globus_generation"])


def saved_fields(engine, row):
    saved = CatalogProgress(engine.transport.runtime).saved_globus_category(row["state"])
    return saved["sku_fields"]


class GlobusReuseTransport(GlobusFieldsTransport):
    def __init__(self, change=None, *, target=False):
        super().__init__(total=2 if change in {"shared_photo", "reusable_later"} else 1,
                         wrong_package=change == "package")
        self.change = change
        self.store_id = OTHER_STORE if change == "store" else STORE_ID
        self.target = target
        if target:
            self.price = 19990

    def product_fields(self, page, data):
        if self.change == "reusable_later":
            earlier, later = data["products"]["items"]
            earlier["id"], later["id"] = "1000", "10000"
        super().product_fields(page, data)
        first = data["products"]["items"][0]
        if self.target:
            first.update(state_id=1, active=True)
        if self.change == "package":
            first["name_required"] = "5%, 500 г"
        elif self.change == "product_path":
            first["url"] = "/products/renamed-tvorog-10000/"
        elif self.change == "photo":
            first["preview_image"]["url"] = image_url("20000")
        elif self.change == "shared_photo":
            second = data["products"]["items"][1]
            second.update(url=None, preview_image={"url": image_url("10000")})

    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        if url.endswith("/catalog:product-list") and json["url"] == OTHER_CATEGORY:
            assert json["category_id"] == 118
            result = await super().json(url, method=method, headers=headers,
                                        json={**json, "url": PATH, "category_id": 117}, **kwargs)
            result["data"].update(url=OTHER_CATEGORY, category={"id": 118, "name": OTHER_TITLE})
            return result
        if url.endswith("/catalog/pdp") and self.change == "product_path":
            assert json["url"] == "/products/renamed-tvorog-10000/"
            result = await super().json(url, method=method, headers=headers,
                                        json={**json, "url": product_path(json["id"])}, **kwargs)
            result["data"]["product"]["url"] = json["url"]
            return result
        if url.endswith("/context") and method == "PATCH":
            assert json["context"]["store_id"] == int(self.store_id)
            json = {**json, "context": {**json["context"], "store_id": int(STORE_ID)}}
        result = await super().json(url, method=method, headers=headers, json=json, **kwargs)
        if url.endswith("/header"):
            result["data"]["menu"]["catalog"].append({"id": 118, "name": OTHER_TITLE, "url": OTHER_CATEGORY})
        elif url.endswith("/directories/stores"):
            result["data"]["stores"][0]["id"] = int(self.store_id)
        elif url.endswith("/context") and method == "GET":
            result["data"]["context"]["store_id"] = int(self.store_id)
        elif url.endswith("/catalog/pdp") and self.change == "partial_label":
            result["data"]["product"]["food_energy"] = {"protein": ENERGY["protein"]}
        elif url.endswith("/catalog/pdp") and self.change == "label_missing":
            result["data"]["product"].pop("food_energy")
        return result


@pytest.fixture
def snapshot_clock(monkeypatch):
    clock = [int(time.time()) - 2 * 86400]

    def iso_now():
        return datetime.fromtimestamp(clock[0], timezone.utc).isoformat()

    monkeypatch.setattr(time, "time", lambda: clock[0])
    for module in (globus_catalog, globus_fields, globus_nutrition, product_media):
        monkeypatch.setattr(module, "now", iso_now)
    return clock


async def seed_field_source(runtime, change=None):
    source = GlobusReuseTransport(change)
    async with local_api(runtime, source) as (engine, api):
        row = await catalogue(api, engine)
        result = await audit(api, row, requests=7, limit=1)
        assert result["status"] == "field_audit_complete"
        assert result["request_budget"]["used"] == 7
        assert source.pdp_skus == source.images == ["10000"]
        return row, saved_fields(engine, row)["10000"]


def all_price_observations(engine):
    with engine.price_history.connect() as db:
        return db.execute("SELECT identity, observed, price FROM prices ORDER BY identity, observed, price").fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_photo", [False, True], ids=["unique_photo", "shared_in_target"])
async def test_globus_reuses_fields_with_original_timestamps(tmp_path, snapshot_clock, shared_photo):
    source, original = await seed_field_source(tmp_path)
    snapshot_clock[0] += 86400
    target = GlobusReuseTransport("shared_photo" if shared_photo else None, target=True)
    async with local_api(tmp_path, target) as (engine, api):
        row = await catalogue(api, engine, category=OTHER_CATEGORY)
        assert row["state"]["globus_generation"] != source["state"]["globus_generation"]
        prices = all_price_observations(engine)
        assert sorted(price for _, _, price in prices) == [109.9] + [199.9] * target.total
        before = len(target.calls)
        reused = await audit(api, row, requests=1, limit=1)
        assert reused["status"] == "field_audit_complete"
        assert reused["request_budget"]["used"] == 0 and len(target.calls) == before
        assert not target.pdp_skus and not target.images
        assert reused["field_audit"]["reused_from_other_category"] == 1
        entry = saved_fields(engine, row)["10000"]
        assert entry["reused_from"] == {
            "source_category_id": 117, "source_generation": source["state"]["globus_generation"],
        }
        assert entry["detail"]["observed_at"] == original["detail"]["observed_at"]
        assert entry["detail"]["context_checked_at"] == original["detail"]["context_checked_at"]
        assert entry["detail"]["nutrition"] == original["detail"]["nutrition"]
        assert entry["photo"]["checked_at"] == original["photo"]["checked_at"]
        fields = reused["catalog_field_coverage"]
        assert fields["nutrition"]["confirmed"] == 1
        assert fields["availability"] == {"confirmed": target.total, "total": target.total}
        if shared_photo:
            assert fields["working_photo"]["confirmed"] == 0
            assert entry["photo"]["state"] == "ambiguous_shared"
        else:
            assert fields["working_photo"]["confirmed"] == 1
            assert entry["photo"]["sha256"] == original["photo"]["sha256"]
        assert all_price_observations(engine) == prices
        assert engine.catalog_queue.get(row["id"]) == row
        saved = next(item for item in (await progress(api))["passes"]
                     if item["published_category"]["path"] == OTHER_CATEGORY)
        assert saved["catalog_field_coverage"] == fields
        assert saved["physical_shelf_verified"] is False


@pytest.mark.asyncio
async def test_globus_prioritizes_later_reusable_fields_then_resumes_earlier_sku(tmp_path, snapshot_clock):
    source, original = await seed_field_source(tmp_path)
    snapshot_clock[0] += 60
    target = GlobusReuseTransport("reusable_later", target=True)
    async with local_api(tmp_path, target) as (engine, api):
        row = await catalogue(api, engine, category=OTHER_CATEGORY)
        ledger = CatalogProgress(engine.transport.runtime)
        before = ledger.saved_globus_category(row["state"])
        assert before["ids"] == ["1000", "10000"] and not before["sku_fields"]
        prices = all_price_observations(engine)
        calls = len(target.calls)

        reused = await audit(api, row, requests=1, limit=1)
        assert reused["status"] == "field_audit_pending"
        assert reused["field_audit"]["reused_from_other_category"] == 1
        assert reused["field_audit"]["pending"] == 1
        assert reused["request_budget"]["used"] == 0 and len(target.calls) == calls
        assert not target.pdp_skus and not target.images
        saved = saved_fields(engine, row)
        assert saved == {"10000": {**original, "reused_from": {
            "source_category_id": 117, "source_generation": source["state"]["globus_generation"],
        }}}

        continued = await audit(api, row, requests=7, limit=1)
        assert continued["status"] == "field_audit_complete" and continued["request_budget"]["used"] == 7
        assert target.pdp_skus == target.images == ["1000"]
        after = ledger.saved_globus_category(row["state"])
        assert set(after["sku_fields"]) == {"1000", "10000"}
        assert after["sku_fields"]["10000"] == saved["10000"]
        assert {k: v for k, v in after.items() if k != "sku_fields"} == {
            k: v for k, v in before.items() if k != "sku_fields"
        }
        assert all_price_observations(engine) == prices


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["store", "package", "product_path", "photo", "expired"])
async def test_globus_only_reuses_fresh_fields_for_the_same_exact_anchor(tmp_path, snapshot_clock, change):
    _, original = await seed_field_source(tmp_path)
    snapshot_clock[0] += 86401 if change == "expired" else 60
    target = GlobusReuseTransport(change, target=True)
    async with local_api(tmp_path, target) as (engine, api):
        row = await catalogue(api, engine, category=OTHER_CATEGORY, store_id=target.store_id)
        prices = all_price_observations(engine)
        result = await audit(api, row, requests=7, limit=1)
        assert result["status"] == "field_audit_complete" and result["request_budget"]["used"] == 7
        assert result["field_audit"]["reused_from_other_category"] == 0
        assert target.pdp_skus == ["10000"] and target.images == ["20000" if change == "photo" else "10000"]
        current = saved_fields(engine, row)["10000"]
        assert current["detail"]["observed_at"] > original["detail"]["observed_at"]
        assert current["photo"]["checked_at"] > original["photo"]["checked_at"]
        assert result["catalog_field_coverage"]["nutrition"]["confirmed"] == 1
        assert result["catalog_field_coverage"]["price"]["confirmed"] == 1
        assert all_price_observations(engine) == prices


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_label", "detail_status"),
    [("partial_label", "observed"), ("label_missing", "label_missing")],
)
async def test_globus_reuses_verified_photo_without_complete_nutrition(tmp_path, snapshot_clock,
                                                                       source_label, detail_status):
    source, original = await seed_field_source(tmp_path, source_label)
    assert original["detail"]["status"] == detail_status and original["photo"]["state"] == "working"
    if source_label == "partial_label":
        assert original["detail"]["nutrition"]["protein"] == ENERGY["protein"]
        assert "kcal" not in original["detail"]["nutrition"]
    else:
        assert "nutrition" not in original["detail"]
    snapshot_clock[0] += 3600
    target = GlobusReuseTransport(target=True)
    async with local_api(tmp_path, target) as (engine, api):
        row = await catalogue(api, engine, category=OTHER_CATEGORY)
        calls = len(target.calls)
        prices = all_price_observations(engine)
        result = await audit(api, row, requests=1, limit=1)
        assert result["status"] == "field_audit_complete" and result["request_budget"]["used"] == 0
        assert len(target.calls) == calls and not target.pdp_skus and not target.images
        assert result["field_audit"]["reused_from_other_category"] == 1
        fields = result["catalog_field_coverage"]
        assert fields["working_photo"] == {"confirmed": 1, "total": 1}
        assert fields["nutrition"] == {"confirmed": 0, "total": 1, "bases": {"100g": 0, "100ml": 0}}
        preserved = saved_fields(engine, row)["10000"]
        assert preserved["reused_from"] == {
            "source_category_id": 117, "source_generation": source["state"]["globus_generation"],
        }
        assert preserved["detail"] == original["detail"]
        assert preserved["photo"] == original["photo"]
        assert all_price_observations(engine) == prices


@pytest.mark.asyncio
async def test_globus_online_status_ages_without_aging_same_day_prices(tmp_path, snapshot_clock):
    transport = GlobusFieldsTransport()
    async with local_api(tmp_path, transport) as (engine, api):
        await catalogue(api, engine)
        first, = (await progress(api))['passes']
        assert first['freshness']['catalog_availability'] == {
            'available': 1, 'temporarily_unavailable': 1, 'unavailable': 0, 'unknown': 1,
        }
        assert first['freshness']['stock']['fresh'] == 2
        assert first['freshness']['price']['fresh'] == 3
        snapshot_clock[0] += 301
        later, = (await progress(api))['passes']
        assert later['freshness']['catalog_availability'] == {
            'available': 0, 'temporarily_unavailable': 0, 'unavailable': 0, 'unknown': 3,
        }
        assert later['freshness']['stock']['stale'] == 2
        assert later['freshness']['price']['fresh'] == 3
        assert later['catalog_availability_counts'] == first['catalog_availability_counts']
        assert later['catalog_field_coverage'] == first['catalog_field_coverage']
        assert later['last_observed_at'] == first['last_observed_at']


@pytest.mark.asyncio
async def test_globus_field_audit_resumes_saved_labels_and_photo_budget(tmp_path):
    initial = GlobusFieldsTransport()
    async with local_api(tmp_path, initial) as (engine, api):
        row = await catalogue(api, engine)
        original_prices = observed_prices(engine)
        first = await audit(api, row, requests=7, limit=2)
        assert first["status"] == "field_audit_pending" and first["stop_reason"] == "request_budget"
        assert first["request_budget"]["used"] == 7
        assert initial.pdp_skus == ["10000", "10001"] and not initial.images
        assert first["catalog_field_coverage"]["nutrition"]["confirmed"] == 2
        assert first["catalog_field_coverage"]["working_photo"]["confirmed"] == 0
        original = saved_fields(engine, row)
        assert set(original) == {"10000", "10001"}
        assert all(entry["photo"]["state"] == "pending" for entry in original.values())
        assert observed_prices(engine) == original_prices

    resumed = GlobusFieldsTransport()
    async with local_api(tmp_path, resumed) as (engine, api):
        done = await audit(api, row, requests=9, limit=3)
        assert done["status"] == "field_audit_complete"
        assert done["request_budget"]["used"] == len(resumed.calls) + len(resumed.images) == 9
        assert resumed.pdp_skus == ["10002"] and resumed.images == ["10000", "10001", "10002"]
        details = saved_fields(engine, row)
        assert {sku: details[sku]["detail"] for sku in original} == {
            sku: entry["detail"] for sku, entry in original.items()
        }
        fields = done["catalog_field_coverage"]
        assert fields["nutrition"] == {"confirmed": 3, "total": 3, "bases": {"100g": 3, "100ml": 0}}
        assert fields["working_photo"] == fields["price"] == {"confirmed": 3, "total": 3}
        assert fields["availability"] == fields["complete_card"] == {"confirmed": 2, "total": 3}
        assert not done["field_audit"]["physical_stock_verified"]
        saved, = (await progress(api))["passes"]
        assert saved["catalog_field_coverage"] == fields
        assert saved["catalog_availability_counts"] == {"available": 1, "temporarily_unavailable": 1, "unknown": 1}
        assert observed_prices(engine) == original_prices
        assert engine.catalog_queue.get(row["id"]) == row

        fresh_offer = Offer(id="10000", catalog_product_id="10000", source="globus", name=TITLE,
                            price_rub=149.99, url="https://www.globus.ru" + product_path("10000"))
        changed_package = fresh_offer.model_copy(update={"name": "Творог 5%, 500 г"})
        priced, other = GlobusLabels(engine.transport.runtime).apply_offers([fresh_offer, changed_package])
        assert priced.price_rub == fresh_offer.price_rub and priced.observed_at == fresh_offer.observed_at
        assert (priced.nutrition.basis, priced.nutrition.protein, priced.nutrition.fat) == ("100g", 16, 0)
        assert priced.metrics["nutrition_observation"]["observed_at"] == original["10000"]["detail"]["observed_at"]
        assert other.nutrition.basis == "unknown"
        assert not (engine.transport.runtime / "globus-labels.sqlite3").exists()

        repeats = await audit(api, row, requests=1, limit=3)
        assert repeats["status"] == "field_audit_complete" and repeats["request_budget"]["used"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("genuine_mismatch", [False, True])
async def test_globus_rechecks_only_legacy_package_separator_failure(tmp_path, monkeypatch, genuine_mismatch):
    class SpacedPackageCatalog(GlobusFieldsTransport):
        def product_fields(self, page, data):
            super().product_fields(page, data)
            data["products"]["items"][0]["name_required"] = "5% , 180 г"

        async def json(self, url, **kwargs):
            data = await super().json(url, **kwargs)
            if url.endswith("/catalog/pdp") and kwargs["json"]["id"] == "10000":
                data["data"]["product"]["name"] = TITLE
            return data

    async def read_legacy_detail(*args):
        detail = await globus_nutrition.read_product_label(*args)
        assert detail["status"] == "identity_unverified"
        detail.pop("identity_check")
        return detail

    initial = SpacedPackageCatalog(total=2, wrong_package=True)
    with monkeypatch.context() as legacy:
        legacy.setattr(globus_nutrition, "PACKAGE_SEPARATOR", re.compile(r", (?=[0-9][0-9.,-]*\s*(?:кг|г|мл|л|шт)\b)"))
        legacy.setattr(globus_fields, "read_product_label", read_legacy_detail)
        async with local_api(tmp_path, initial) as (engine, api):
            row = await catalogue(api, engine)
            prices = observed_prices(engine)
            first = await audit(api, row, requests=7, limit=2)
            assert initial.pdp_skus == ["10000", "10001"]
            assert first["status"] == "field_audit_complete"
            previous = saved_fields(engine, row)

    resumed = GlobusFieldsTransport(total=2, wrong_package=genuine_mismatch)
    async with local_api(tmp_path, resumed) as (engine, api):
        saved = CatalogProgress(engine.transport.runtime).saved_globus_category(row["state"])
        assert globus_fields.pending_field_skus(saved) == ["10000"]
        short = await audit(api, row, requests=1, limit=2)
        assert short["stop_reason"] == "request_budget" and short["request_budget"]["used"] == 0
        assert not resumed.pdp_skus and saved_fields(engine, row) == previous

        retry = await audit(api, row, requests=7, limit=2)
        assert retry["status"] == "field_audit_complete"
        assert resumed.pdp_skus == ["10000"]
        assert resumed.images == ([] if genuine_mismatch else ["10000"])
        assert retry["request_budget"]["used"] == len(resumed.calls) + len(resumed.images)
        fields = saved_fields(engine, row)
        assert fields["10001"] == previous["10001"]
        if genuine_mismatch:
            assert fields["10000"]["detail"]["status"] == "identity_unverified"
            assert fields["10000"]["detail"]["identity_check"] == globus_nutrition.PACKAGE_SEPARATOR_IDENTITY_CHECK
        else:
            assert fields["10000"]["detail"]["status"] == "observed"
            assert fields["10000"]["photo"]["state"] == "working"
        assert retry["catalog_field_coverage"]["working_photo"]["confirmed"] == int(not genuine_mismatch)
        assert observed_prices(engine) == prices and engine.catalog_queue.get(row["id"]) == row

    async with local_api(tmp_path, resumed) as (engine, api):
        repeat = await audit(api, row, requests=1, limit=2)
        assert repeat["status"] == "field_audit_complete" and repeat["request_budget"]["used"] == 0
        assert saved_fields(engine, row) == fields
        assert resumed.pdp_skus == ["10000"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["wrong_store", "wrong_generation", "wrong_package"])
async def test_globus_rejects_mismatched_store_generation_or_variant(tmp_path, failure):
    transport = GlobusFieldsTransport(total=1, wrong_store=failure == "wrong_store",
                                      wrong_package=failure == "wrong_package")
    async with local_api(tmp_path, transport) as (engine, api):
        row = await catalogue(api, engine)
        prices = observed_prices(engine)
        generation = "0" * 32 if failure == "wrong_generation" else None
        result = await audit(api, row, requests=7, limit=1, generation=generation)
        fields = saved_fields(engine, row)
        if failure == "wrong_generation":
            assert result["status"] == "catalog_generation_changed"
            assert result["request_budget"]["used"] == 0 and not transport.pdp_skus and not fields
        elif failure == "wrong_store":
            assert result["status"] == "context_unverified" and result["read_failure"]["stage"] == "context_after"
            assert result["request_budget"]["used"] == 6 and transport.pdp_skus == ["10000"] and not fields
        else:
            assert result["status"] == "field_audit_complete"
            assert result["field_audit"]["detail_failures"] == {"identity_unverified": 1}
            assert fields["10000"]["detail"]["status"] == "identity_unverified"
            assert "nutrition" not in fields["10000"]["detail"]
        saved, = (await progress(api))["passes"]
        assert saved["catalog_field_coverage"]["nutrition"]["confirmed"] == 0
        assert saved["catalog_field_coverage"]["working_photo"]["confirmed"] == 0
        assert not transport.images and observed_prices(engine) == prices


@pytest.mark.asyncio
async def test_globus_excludes_shared_photo_urls_and_bytes(tmp_path):
    transport = GlobusFieldsTransport(total=4, duplicate_photos=True)
    async with local_api(tmp_path, transport) as (engine, api):
        row = await catalogue(api, engine)
        result = await audit(api, row, requests=13, limit=4)
        assert result["status"] == "field_audit_complete" and result["request_budget"]["used"] == 11
        assert transport.images == ["10000", "10001"]
        assert result["field_audit"]["shared_photo_urls"] == result["field_audit"]["shared_photo_digests"] == 2
        assert result["catalog_field_coverage"]["working_photo"] == {"confirmed": 0, "total": 4}
        assert result["catalog_field_coverage"]["nutrition"]["confirmed"] == 4
        saved, = (await progress(api))["passes"]
        assert saved["catalog_field_coverage"] == result["catalog_field_coverage"]


@pytest.mark.asyncio
async def test_globus_unlinked_sku_can_disprove_photo_uniqueness(tmp_path):
    class UnlinkedSkuTransport(GlobusFieldsTransport):
        def product_fields(self, page, data):
            super().product_fields(page, data)
            data["products"]["items"][3].pop("url")

    transport = UnlinkedSkuTransport(total=4, duplicate_photos=True)
    async with local_api(tmp_path, transport) as (engine, api):
        row = await catalogue(api, engine)
        result = await audit(api, row, requests=13, limit=4)
        assert result["field_audit"]["without_variant_anchor"] == 1
        assert saved_fields(engine, row)["10002"]["photo"]["state"] == "ambiguous_shared"
        assert transport.images == ["10000", "10001"]


@pytest.mark.asyncio
async def test_globus_detail_failure_preserves_earlier_skus_and_does_not_block_the_rest(tmp_path):
    transport = GlobusFieldsTransport(total=7, failed_sku="10001")
    async with local_api(tmp_path, transport) as (engine, api):
        row = await catalogue(api, engine)
        first = await audit(api, row, requests=13, limit=4)
        assert first["stop_reason"] == "category_detail_unavailable"
        assert first["field_audit"]["details_verified"] == 1
        assert first["field_audit"]["pending"] == 6
        assert transport.pdp_skus == ["10000", "10001"]
        second = await audit(api, row, requests=13, limit=4)
        assert second["field_audit"]["details_verified"] == 5
        assert transport.pdp_skus[-4:] == ["10002", "10003", "10004", "10005"]
        transport.failed_sku = None
        last = await audit(api, row, requests=13, limit=4)
        assert last["status"] == "field_audit_complete"
        assert last["field_audit"]["details_verified"] == 7
        assert transport.pdp_skus[-2:] == ["10006", "10001"]


@pytest.mark.asyncio
async def test_gallery_photo_replaces_a_shared_preview_only_for_the_exact_observed_package(tmp_path):
    from grocery.globus_gallery import apply_gallery_photos, publish_gallery_photo
    from grocery.models import Offer, now
    from grocery.product_media import attach_photo, saved_photo

    sku, sibling = '10002', '10003'
    names = {sku: 'Творог 5%, 2×180 г', sibling: TITLE}

    class MultipackTransport(GlobusFieldsTransport):
        def product_fields(self, page, data):
            super().product_fields(page,data)
            for item in data['products']['items']:
                if item['id'] in names:
                    item.update(name_optional='Творог',name_required=names[item['id']].removeprefix('Творог '))

        async def json(self, url, *, method='GET', headers=None, json=None, **kwargs):
            if url.endswith('/catalog:product-list') and json['url']==OTHER_CATEGORY:
                result = await super().json(url,method=method,headers=headers,
                                            json={**json,'url':PATH,'category_id':117},**kwargs)
                result['data'].update(url=OTHER_CATEGORY,category={'id':118,'name':OTHER_TITLE})
                return result
            result = await super().json(url,method=method,headers=headers,json=json,**kwargs)
            if url.endswith('/catalog/pdp') and json['id'] in names:
                result['data']['product']['name'] = names[json['id']]
            elif url.endswith('/header'):
                result['data']['menu']['catalog'].append({'id':118,'name':OTHER_TITLE,'url':OTHER_CATEGORY})
            return result

    transport = MultipackTransport(total=4, duplicate_photos=True)
    async with local_api(tmp_path, transport) as (engine, api):
        row = await catalogue(api,engine)
        initial = await audit(api,row,requests=13,limit=4)
        assert initial['catalog_field_coverage']['working_photo']['confirmed'] == 0
        target = CatalogProgress(tmp_path).saved_globus_category(row['state'])
        shared, unique = image_url(sku), image_url('99900')
        transport.duplicate_photos = False
        unique_digest = hashlib.sha256(transport.photo(httpx.Request('GET',unique)).content).hexdigest()
        transport.duplicate_photos = True
        proof = {
            'source':'globus','store_id':STORE_ID,'verified_store':row['state']['store'],
            'store_context_rechecked':True,'category_id':117,'generation':row['state']['globus_generation'],
            'details':{code:{'status':'observed','returned_sku':code,'returned_name':names[code],
                'returned_product_path':product_path(code),'observed_at':now(),
                'media_urls':{'images':[shared,unique] if code==sku else [shared]}} for code in (sku,sibling)},
            'asset_checks':{sku:{'state':'working','url':unique,'checked_at':now(),'mime':'image/png',
                                'sha256':unique_digest,'pictured_units':2,'pack_size_visible_verified':True}},
        }
        missing_sibling = {**proof,'details':{**proof['details'], sibling:{}}}
        with pytest.raises(ValueError,match='globus_gallery_variant_unverified'):
            publish_gallery_photo(tmp_path,row['id'],sku,missing_sibling)
        assert publish_gallery_photo(tmp_path,row['id'],sku,proof)
        read, = (await progress(api))['passes']
        assert read['catalog_field_coverage']['working_photo'] == {'confirmed':1,'total':4}

        original = Offer.model_validate(target['sku_prices'][sku])
        attach_photo(original,sku,original.name,[shared],now())
        sibling_offer = Offer.model_validate(target['sku_prices'][sibling])
        other = original.model_copy(update={'store':original.store.model_copy(update={'id':OTHER_STORE})})
        exact, single, different_store = apply_gallery_photos(tmp_path,[original,sibling_offer,other])
        assert saved_photo(exact)['images'] == [unique]
        assert saved_photo(exact)['verification']['sha256'] == unique_digest
        assert single == sibling_offer and different_store == other

        from grocery.list_workflow import Media
        media = Media(engine)
        media.save(original, {'id':sku,'name':original.name,'images':[shared],'observed_at':now()})
        assert media.key(exact) != media.key(original)
        assert media.cached(exact)['primary_url'] == unique
        assert await media.download(exact,unique) is None
        assert media.cached(exact)['cached_image'] is None
        transport.duplicate_photos = False
        downloaded = await media.download(exact,unique)
        assert downloaded == {'cached_image':media.key(exact)+'.png','mime':'image/png'}
        transport.duplicate_photos = True

        restored, = apply_gallery_photos(tmp_path/'absent',[exact])
        assert media.cached(restored)['primary_url'] == shared
        assert saved_photo(restored)['images'] == [shared]
        assert restored.price_rub == original.price_rub and restored.observed_at == original.observed_at

        child = await catalogue(api,engine,category=OTHER_CATEGORY)
        before = len(transport.calls)
        reused = await audit(api,child,requests=1,limit=2)
        assert reused['request_budget']['used'] == 0 and len(transport.calls) == before
        assert reused['field_audit']['reused_from_other_category'] == 2
        fields = saved_fields(engine,child)
        assert fields[sku]['photo']['url'] == unique
        assert fields[sibling]['photo']['state'] == 'ambiguous_shared'
        assert reused['catalog_field_coverage']['working_photo'] == {'confirmed':1,'total':4}
        assert reused['catalog_field_coverage']['nutrition']['confirmed'] == 2


@pytest.mark.asyncio
async def test_reviewed_package_label_updates_branch_progress_and_search(tmp_path):
    from grocery.catalog_labels import apply_product_labels, verified_label_origin
    from grocery.globus_package_labels import publish_package_label
    from grocery.models import now
    from grocery.product_media import attach_photo

    transport = GlobusReuseTransport('partial_label')
    async with local_api(tmp_path, transport) as (engine, api):
        row = await catalogue(api, engine)
        done = await audit(api, row, requests=7, limit=1)
        assert done['catalog_field_coverage']['nutrition']['confirmed'] == 0
        sku = '10000'
        target = CatalogProgress(tmp_path).saved_globus_category(row['state'])
        entry = target['sku_fields'][sku]
        search_offer = Offer.model_validate(target['sku_prices'][sku])
        preview = entry['variant_anchor']['photo_url']
        attach_photo(search_offer, sku, TITLE, [preview], search_offer.observed_at)
        original = apply_product_labels(tmp_path, [search_offer])[0]
        assert original.nutrition.protein == 16 and original.nutrition.carbs is None
        url = image_url('99900')
        image = tmp_path / 'label.png'
        image.write_bytes(transport.photo(httpx.Request('GET', url)).content)
        stamp = now()
        review = {'sku': sku, 'gtin': '80310334', 'product_name': TITLE, 'package_g': 180,
                  'photo': {'state': 'working', 'url': url, 'sha256': hashlib.sha256(image.read_bytes()).hexdigest(),
                            'mime': 'image/png', 'checked_at': stamp},
                  'nutrition': {'basis': '100g', 'kcal': 121, 'protein': 16, 'fat': 0, 'carbs': 3}}
        report = {'source': 'globus', 'store_id': STORE_ID, 'store_context_rechecked': True,
                  'generation': row['state']['globus_generation'], 'category_id': 117,
                  'reviewed_package_label': review,
                  'details': {sku: entry['detail'] | {'media_urls': {'images': [preview, url]},
                                                    'retailer_barcodes': ['80310334']}}}
        with pytest.raises(ValueError, match='globus_package_context_unverified'):
            publish_package_label(tmp_path, row['id'], report | {'generation': 'expired'}, image)
        assert publish_package_label(tmp_path, row['id'], report, image) == 1
        assert publish_package_label(tmp_path, row['id'], report, image) == 0
        saved, = (await progress(api))['passes']
        assert saved['catalog_field_coverage']['nutrition']['confirmed'] == 1
        assert saved['field_audit']['nutrition_evidence'] == {
            'native_complete': 0, 'package_photo_completed': 1, 'conflicts': 0}

        foreign = original.model_copy(update={'store': original.store.model_copy(update={'id': OTHER_STORE})})
        updated, untouched = apply_product_labels(tmp_path, [search_offer, foreign])
        assert updated.nutrition.carbs == 3 and untouched.nutrition.carbs is None
        assert verified_label_origin(updated)['source_url'] == url
        assert updated.price_rub == original.price_rub and updated.observed_at == original.observed_at
        assert apply_product_labels(tmp_path, [updated])[0] == updated

        changed = updated.model_copy(deep=True)
        attach_photo(changed, sku, TITLE, [image_url('88888')], changed.observed_at)
        refreshed, = apply_product_labels(tmp_path, [changed])
        assert refreshed.nutrition.carbs is None

        child = await catalogue(api, engine, category=OTHER_CATEGORY)
        reused = await audit(api, child, requests=1, limit=1)
        assert reused['catalog_field_coverage']['nutrition']['confirmed'] == 1
        assert reused['request_budget']['used'] == 0
        alternative = review | {'nutrition': review['nutrition'] | {'carbs': 7}}
        child_report = report | {'reviewed_package_label': alternative, 'category_id': 118,
                                 'generation': child['state']['globus_generation']}
        assert publish_package_label(tmp_path, child['id'], child_report, image) == 1
        passes = (await progress(api))['passes']
        assert len(passes) == 2
        for saved in passes:
            assert saved['catalog_field_coverage']['nutrition']['confirmed'] == 0
            assert saved['field_audit']['nutrition_evidence']['conflicts'] == 1
        repeated = await audit(api, row, requests=1, limit=1)
        assert repeated['catalog_field_coverage']['nutrition']['confirmed'] == 0
        conflict, = apply_product_labels(tmp_path, [updated])
        assert conflict.nutrition.carbs is None and verified_label_origin(conflict) is None
        assert conflict.metrics['nutrition_evidence']['state'] == 'conflicting'
        assert conflict.price_rub == updated.price_rub and conflict.observed_at == updated.observed_at
