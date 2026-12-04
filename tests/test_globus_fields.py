from contextlib import asynccontextmanager
from io import BytesIO

import httpx
import pytest
from PIL import Image

from grocery.budget import BudgetClient, consume
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.globus_label_store import GlobusLabels
from grocery.models import Offer
from tests.test_globus_queue import GlobusQueueTransport, observed_prices, plan, progress, submit
from tests.test_magnolia_category import category_api


TITLE = "Творог 5%, 180 г"
ENERGY = {"energy": 121, "protein": 16, "fat": 0, "carbohydrate": 3}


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


async def catalogue(api, engine):
    registration = await plan(api)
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
