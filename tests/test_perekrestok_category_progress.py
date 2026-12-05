from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import httpx
import pytest

from grocery import perekrestok_catalog as catalog
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.perekrestok_progress import import_category_pass
from tests.test_magnolia_category import category_api
from tests.test_perekrestok_native import CatalogTreeReader


STORE_ID = "410"
CATEGORY_ID = 117
FIRST_PRODUCT = "4000001"
LAST_PRODUCT = "4000051"


@pytest.fixture(autouse=True)
def block_external_http(monkeypatch):
    send = httpx.AsyncClient.send

    async def local_only(client, request, *args, **kwargs):
        assert request.url.host == "test", f"Unexpected HTTP request to {request.url}"
        return await send(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", local_only)


async def category_report(monkeypatch):
    class CategoryReader(CatalogTreeReader):
        async def rpc(self, route, method="GET", body=None):
            if route != "catalog/product/feed":
                return await super().rpc(route, method, body)
            number = body["page"]
            assert method == "POST" and body["filter"] == {"category": CATEGORY_ID} and body["perPage"] == 48
            start, end = (4000001, 4000049) if number == 1 else (4000049, 4000052)
            rows = []
            for sku in range(start, end):
                item = {"masterData": {"plu": sku, "slug": f"tvorog-{sku}", "unitName": "шт", "quantum": 1000},
                        "title": "Творог 5% Тестовый 180 г", "primaryCategory": {"id": 373}}
                if sku in {int(FIRST_PRODUCT), int(LAST_PRODUCT)}:
                    item.update(priceTag={"price": 4999 if number == 1 else 5999}, balanceState="few")
                rows.append(item)
            return {"sapId": "2017", "categoryId": CATEGORY_ID, "items": rows,
                    "paginator": {"current": number, "step": 48, "nextPageExists": number == 1}}

    now = datetime.now(timezone.utc)
    stamps = iter((now - timedelta(seconds=3), now - timedelta(seconds=2), now - timedelta(seconds=1)))
    monkeypatch.setattr(catalog, "now", lambda: next(stamps).isoformat())
    result = await catalog.read_category_products(CategoryReader(), STORE_ID, CATEGORY_ID, max_pages=2)
    assert result["status"] == "observed" and result["end_of_feed_reported"]
    assert [page["rows_returned"] for page in result["pages"]] == [48, 3]
    return result


def persisted_progress(runtime):
    progress = CatalogProgress(runtime)
    with sqlite3.connect(progress.path) as db:
        return db.execute("SELECT key, data FROM passes ORDER BY key").fetchall()


@pytest.mark.asyncio
async def test_imported_category_windows_survive_reopen_without_certifying_unknown_total(tmp_path, monkeypatch):
    report = await category_report(monkeypatch)
    original_report = deepcopy(report)
    opening, tail = report["pages"]
    import_category_pass(tmp_path, report, STORE_ID)
    saved = persisted_progress(tmp_path)
    (_, stored_json), = saved
    stored = json.loads(stored_json)
    assert stored["ids"] == sorted(opening["sku_rows"] + tail["sku_rows"])
    assert {sku: (price["price_rub"], price["observed_at"]) for sku, price in stored["sku_prices"].items()} == {
        FIRST_PRODUCT: (49.99, opening["observed_at"]), LAST_PRODUCT: (59.99, tail["observed_at"]),
    }

    engine = Engine(tmp_path)
    try:
        import_category_pass(tmp_path, report, STORE_ID)
        assert persisted_progress(tmp_path) == saved and report == original_report
        async with category_api(engine) as api:
            response = (await api.get("/api/catalog-progress")).raise_for_status().json()
        row, = response["passes"]
        assert (row["source"], row["channel"], row["scope"]) == (
            "perekrestok", "direct", "selected_store_category_feed")
        assert row["store"]["id"] == STORE_ID and row["store"]["address"] == report["selected_store"]["address"]
        assert row["pages"] == 2 and row["unique_products_read"] == 51
        assert row["end_reached"] is True and row["complete"] is False
        assert row["total"] is None and row["percent"] is None and row["full_assortment_verified"] is False
        fields = row["catalog_field_coverage"]
        assert fields["assortment"] == {"confirmed": 51, "total": None, "total_basis": "unknown"}
        assert fields["price"] == fields["availability"] == {"confirmed": 2, "total": 51}
        assert fields["exact_name"] == {"confirmed": 51, "total": 51}
        assert fields["working_photo"] == fields["complete_card"] == {"confirmed": 0, "total": 51}
        assert row["physical_shelf_verified"] is False
        category = row["published_category"]
        assert category["category_id"] == CATEGORY_ID and category["selected_sap_id"] == "2017"
        assert category["read_started_at"] == opening["observed_at"]
        assert category["windows"] == [{"page": 1, "observed_at": opening["observed_at"], "rows": 48},
                                       {"page": 2, "observed_at": tail["observed_at"], "rows": 3}]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["overlap", "selector", "store", "sap", "same_stamp_price"])
async def test_invalid_category_evidence_cannot_alter_a_saved_branch_pass(tmp_path, monkeypatch, corruption):
    report = await category_report(monkeypatch)
    import_category_pass(tmp_path, report, STORE_ID)
    saved = persisted_progress(tmp_path)
    if corruption == "overlap":
        opening, tail = report["pages"]
        duplicate = opening["sku_rows"][1]
        tail["sku_rows"][0] = duplicate
        tail["product_observations"][0]["sku"] = duplicate
        report["unique_skus_returned"] -= 1
    elif corruption == "selector":
        report["request_filter"]["promoOnly"] = True
    elif corruption == "store":
        report["selected_store"]["id"] = "411"
    elif corruption == "sap":
        report["selected_sap_id"] = ""
    elif corruption == "same_stamp_price":
        report["pages"][0]["offers"][0]["price_rub"] += 1
    with pytest.raises(ValueError):
        import_category_pass(tmp_path, report, STORE_ID)
    assert persisted_progress(tmp_path) == saved
