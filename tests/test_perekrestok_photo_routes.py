from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery import perekrestok_catalog, wishlist
from grocery.budget import BudgetClient
from grocery.engine import Engine
from grocery.models import Nutrition, Offer, SearchRequest, SourceResult, Store, now
from grocery.perekrestok_photos import PerekrestokPhotos
from grocery.product_media import attach_photo
from tests.test_globus_label_routes import install_search_product_route, prices
from tests.test_perekrestok_labels import SKU, TITLE, minutes_ago, offer
from tests.test_perekrestok_native import photo_queue_seed, tiny_product_photo


STORE_ID = "410"
PHOTO = f"https://tsx.x5static.net/{SKU}.png"
NUTRITION = Nutrition(basis="100g", kcal=121, protein=16, fat=5, carbs=3)


async def verified_report():
    seed = photo_queue_seed()
    page = seed["pages"][0]
    page.update(observed_at=minutes_ago(5), sku_rows=[SKU],
                product_observations=page["product_observations"][:1])
    page["offers"][0]["observed_at"] = page["observed_at"]
    body = tiny_product_photo((80, 90, 100))
    calls = []

    def serve_image(request):
        calls.append(str(request.url))
        assert request.method == "GET" and str(request.url) == PHOTO
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=body)

    async with BudgetClient(transport=httpx.MockTransport(serve_image)) as http:
        report = await perekrestok_catalog.inspect_catalog(
            SimpleNamespace(http=http), STORE_ID, labels_from=seed, verify_photos=True, max_requests=1)

    assert calls == [PHOTO] and report["request_budget"] == {"limit": 1, "used": 1}
    assert report["field_coverage"]["working_photo"] == {"confirmed": 1, "total": 1}
    proof = report["photo_checks"][SKU].copy()
    assert proof.pop("observed_at") == page["observed_at"]
    assert proof["sha256"] == sha256(body).hexdigest()
    return seed, report, proof


def block_external_http(monkeypatch):
    send = httpx.AsyncClient.send

    async def local_only(client, request, *args, **kwargs):
        assert request.url.host == "local", f"Unexpected HTTP request to {request.url}"
        return await send(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", local_only)


def retailer_offer(seed, *, photo=PHOTO, **changes):
    store = Store(id=STORE_ID, name="Перекрёсток", address=seed["selected_store"]["address"],
                  latitude=55.8, longitude=37.7, distance_m=50)
    row = offer(**({"store": store, "fulfillment": "pickup", "sales_channel": "direct",
                    "nutrition": NUTRITION, "stock_evidence": "perekrestok_retail_feed_balance_state",
                    "metrics": {"nutrition_observation": {"scope": "perekrestok_product_label",
                        "observed_at": minutes_ago(1), "cache_hit": False}}} | changes))
    attach_photo(row, row.catalog_product_id, row.name, [photo], row.observed_at)
    return row


def mock_source(monkeypatch, engine, *rows):
    calls = []

    async def fetch(source, request):
        assert source == "perekrestok"
        calls.append(source)
        return SourceResult(source=source, status="partial", read_method="native_browser",
                            offers=[row.model_copy(deep=True) for row in rows], observed_at=rows[0].observed_at)

    monkeypatch.setattr(engine, "_fetch_source", fetch)
    return calls


def assert_photo_and_offer(current, previous, proof, listed_at):
    photo = current.metrics["product_photo"]
    assert photo["sku"] == SKU and photo["images"] == [PHOTO]
    assert photo["verification"] == proof and photo["observed_at"] == listed_at
    assert current.metrics["nutrition_observation"] == previous.metrics["nutrition_observation"]
    assert current.model_dump(exclude={"metrics", "cache_hit"}) == previous.model_dump(
        exclude={"metrics", "cache_hit"})


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same_variant_and_url", "new_url", "other_package"])
async def test_category_photo_read_reuses_only_exact_recent_proof(tmp_path, change):
    seed, report, proof = await verified_report()
    photos = PerekrestokPhotos(tmp_path)
    assert photos.publish(seed, report, STORE_ID) == 1
    refreshed = deepcopy(seed)
    page = refreshed["pages"][0]
    page["observed_at"] = now()
    assert page["observed_at"] > proof["checked_at"]
    if change == "new_url":
        page["product_observations"][0]["photo_urls"] = ["https://tsx.x5static.net/new-photo.png"]
    if change == "other_package":
        for item in (page["product_observations"][0], page["offers"][0]):
            item["name"] = item["name"].replace("180г", "200г")
    calls = []

    def serve_image(request):
        calls.append(str(request.url))
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=tiny_product_photo((20, 40, 60)))

    async with BudgetClient(transport=httpx.MockTransport(serve_image)) as http:
        transport = SimpleNamespace(runtime=tmp_path, http=http)
        checked = await perekrestok_catalog.inspect_catalog(
            transport, STORE_ID, labels_from=refreshed, verify_photos=True, max_requests=1)
        projected = checked["photo_checks"][SKU]
        assert projected["observed_at"] == page["observed_at"]
        replay = await perekrestok_catalog.inspect_catalog(
            transport, STORE_ID, labels_from=refreshed, labels_previous=checked, verify_photos=True, max_requests=1)
        assert replay["request_budget"]["used"] == 0 and replay["photo_checks"] == checked["photo_checks"]

    if change == "same_variant_and_url":
        assert not calls and checked["request_budget"]["used"] == 0
        assert projected["checked_at"] == proof["checked_at"] and projected["sha256"] == proof["sha256"]
        assert projected["evidence_listed_at"] == seed["pages"][0]["observed_at"]
        assert photos.publish(refreshed, checked, STORE_ID) == 0
    else:
        assert len(calls) == checked["request_budget"]["used"] == 1
        assert projected["sha256"] != proof["sha256"] and "evidence_listed_at" not in projected
        assert photos.publish(refreshed, checked, STORE_ID) == 1


@pytest.mark.asyncio
async def test_verified_category_photo_reaches_existing_snapshot_and_fresh_and_cached_search(tmp_path, monkeypatch):
    seed, report, proof = await verified_report()
    block_external_http(monkeypatch)
    engine = Engine(tmp_path)
    source_offer = retailer_offer(seed)
    calls = mock_source(monkeypatch, engine, source_offer)
    request = SearchRequest(query="творог", sources=["perekrestok"])
    app = FastAPI()
    jobs = wishlist.install(app, engine)
    install_search_product_route(app, engine)
    try:
        initial = await engine.run_source("perekrestok", request)
        original, = initial.offers
        assert "verification" not in original.metrics["product_photo"] and original.nutrition == NUTRITION
        original_prices = prices(engine)
        assert len(original_prices) == 1
        search_id = engine._save_snapshot(request, [initial])
        snapshot_before = engine._get_snapshot(search_id).results[0].model_dump_json()
        wishes = app.state.wishlist
        token = wishes.register("saved-perekrestok", [original.model_dump()], "Творог")
        key = wishlist.key_of(original.model_dump())
        wishes.import_selection("saved-perekrestok", token, [key], 1)
        newer = original.model_copy(update={"price_rub": 79.99, "observed_at": minutes_ago(1)})
        wishes.update_check(key, newer.model_dump(), "refreshed", newer.observed_at)
        wishlist_before = wishes.path.read_bytes()

        photos = PerekrestokPhotos(tmp_path)
        with pytest.raises(ValueError, match="label_resume_unverified"):
            photos.publish(seed, report | {"seed_fingerprint": "0" * 64}, STORE_ID)
        assert not photos.path.exists()
        assert photos.publish(seed, report, STORE_ID) == 1

        listed_at = seed["pages"][0]["observed_at"]
        cached_request = request.model_copy(update={"refresh": False})
        cached = await engine.run_source("perekrestok", cached_request)
        assert cached.cache_hit and cached.offers[0].cache_hit and len(calls) == 1
        assert_photo_and_offer(cached.offers[0], original, proof, listed_at)
        fresh = await engine.run_source("perekrestok", request)
        assert not fresh.cache_hit and not fresh.offers[0].cache_hit and len(calls) == 2
        assert_photo_and_offer(fresh.offers[0], original, proof, listed_at)

        comparison = await engine.search(cached_request)
        ranked, = [item for group in comparison["groups"].values() for item in group if item["id"] == original.id]
        assert ranked["metrics"]["product_photo"]["verification"] == proof
        async with httpx.AsyncClient(base_url="http://local", transport=httpx.ASGITransport(app=app)) as api:
            details = await api.get(f"/api/search/{search_id}/product", params={"source": "perekrestok", "offer_id": original.id})
            assert_photo_and_offer(Offer.model_validate(details.raise_for_status().json()["product"]),
                                   original, proof, listed_at)
            wish, = (await api.get("/api/wishlist")).raise_for_status().json()["items"]
            assert_photo_and_offer(Offer.model_validate(wish["current"]), newer, proof, listed_at)
            assert wish["selected_offer"] == original.model_dump()

        assert len(calls) == 2 and prices(engine) == original_prices
        assert engine._get_snapshot(search_id).results[0].model_dump_json() == snapshot_before
        assert wishes.path.read_bytes() == wishlist_before
    finally:
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_verified_photo_does_not_replace_a_new_url_or_confirm_the_wrong_package(tmp_path, monkeypatch):
    seed, report, _ = await verified_report()
    block_external_http(monkeypatch)
    engine = Engine(tmp_path)
    changed_image = retailer_offer(seed, photo="https://tsx.x5static.net/new-photo.png")
    other_package = retailer_offer(seed, name=TITLE.replace("180г", "200г"), amount=200)
    calls = mock_source(monkeypatch, engine, changed_image, other_package)
    try:
        assert PerekrestokPhotos(tmp_path).publish(seed, report, STORE_ID) == 1
        request = SearchRequest(query="творог", sources=["perekrestok"])
        fresh = await engine.run_source("perekrestok", request)
        for current, original in zip(fresh.offers, (changed_image, other_package), strict=True):
            assert current.metrics["product_photo"] == original.metrics["product_photo"]
            assert "verification" not in current.metrics["product_photo"]
        assert calls == ["perekrestok"]
    finally:
        await engine.transport.close()


def test_saved_photo_loses_expired_proof_when_local_index_is_missing(tmp_path):
    photo_store = PerekrestokPhotos(tmp_path)
    original = retailer_offer(photo_queue_seed())
    proof = {'state': 'working', 'url': PHOTO, 'mime': 'image/png',
             'sha256': 'a'*64, 'checked_at': minutes_ago(31*24*60)}
    original.metrics['product_photo']['verification'] = proof
    expected = original.metrics['product_photo'].copy()
    expected.pop('verification')

    projected, = photo_store.apply_offers([original])
    assert projected.metrics['product_photo'] == expected
    assert projected.model_dump(exclude={'metrics'}) == original.model_dump(exclude={'metrics'})
    assert original.metrics['product_photo']['verification'] == proof
    assert not photo_store.path.exists()
