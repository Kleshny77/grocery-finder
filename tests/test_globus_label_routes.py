"""Offline integration of exact Globus labels and the normal read projections."""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from grocery import list_workflow, wishlist
from grocery.engine import Engine
from grocery.globus_label_store import GlobusLabels, LABEL_SCOPE, LABEL_SOURCE_URL
from grocery.jobs import SearchJobs
from grocery.models import Nutrition, Offer, SearchRequest, SourceResult, Store


SKU = "000000000000743914_ST"
TITLE = "Какао-напиток растворимый Хрутка, 480г"
PRODUCT = "/products/kakao-napitok-rastvorimyj-xrutka-480g-743914_ST/"


def stamp(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def saved_offer():
    price_stamp = stamp(10)
    return Offer(source="globus", sales_channel="direct", id=SKU, catalog_product_id=SKU,
                 name=TITLE, url="https://www.globus.ru" + PRODUCT, price_rub=389.99,
                 price_condition="Без карты", amount=480, amount_unit="g", price_basis="package",
                 fulfillment="pickup", store_context_verified=True,
                 store=Store(id="5017", name="Глобус", address="Москва, Тестовая улица, 1",
                             latitude=55.8084, longitude=37.7601, distance_m=50),
                 stock=3, availability="confirmed", stock_evidence="saved_exact_store_response",
                 observed_at=price_stamp, stock_observed_at=price_stamp,
                 metrics={"product_photo": {"status": "exact_package"}, "sentinel": {"saved": True}})


def publish(runtime, old, *, protein=5):
    observed = stamp(1)
    attempt = {"source": "globus", "sales_channel": "direct", "scope": LABEL_SCOPE,
               "source_url": LABEL_SOURCE_URL, "status": "observed", "selected_store_id": "5017",
               "selected_store_verified": True, "sku": old.catalog_product_id, "returned_sku": old.catalog_product_id,
               "name": old.name, "product_path": PRODUCT, "returned_product_path": PRODUCT,
               "observed_at": observed, "context_checked_at": observed,
               "nutrition": Nutrition(basis="100g", kcal=370, protein=protein, fat=2, carbs=80).model_dump()}
    assert GlobusLabels(runtime).publish([attempt]) == 1
    return observed


def source_fixture(monkeypatch, engine, old):
    fetches = []
    async def fetch(source, request):
        assert source == "globus"
        fetches.append(request.allow_loyalty)
        row = old.model_copy(deep=True, update={
            "price_rub": 369.99 if request.allow_loyalty else 389.99,
            "requires_loyalty": request.allow_loyalty,
            "price_condition": "По карте" if request.allow_loyalty else "Без карты",
            "regular_price_rub": 389.99 if request.allow_loyalty else None,
        })
        return SourceResult(source=source, status="partial", read_method="api", offers=[row],
                            observed_at=old.observed_at)
    monkeypatch.setattr(engine, "_fetch_source", fetch)
    return fetches


def prices(engine):
    with sqlite3.connect(engine.price_history.path) as db:
        return db.execute("SELECT identity,observed,price FROM prices ORDER BY identity,observed,price").fetchall()


def assert_trade_unchanged(current, original):
    assert current.model_dump(exclude={"nutrition", "metrics", "cache_hit"}) == original.model_dump(
        exclude={"nutrition", "metrics", "cache_hit"})
    assert current.metrics == original.metrics | {"nutrition_observation": current.metrics["nutrition_observation"]}


@pytest.fixture(autouse=True)
def reject_retailer_traffic(monkeypatch):
    send = httpx.AsyncClient.send
    async def local_only(client, request, *args, **kwargs):
        assert request.url.host == "local", "This regression must not contact a retailer"
        return await send(client, request, *args, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "send", local_only)


@pytest.mark.asyncio
async def test_fresh_and_cached_engine_apply_local_label_without_replaying_old_prices(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    old = saved_offer()
    fetches = source_fixture(monkeypatch, engine, old)
    request = SearchRequest(query="какао", sources=["globus"])
    try:
        first = await engine.run_source("globus", request)
        assert first.offers[0].nutrition.basis == "unknown"
        history_before = prices(engine)
        history_bytes = engine.price_history.path.read_bytes()
        label_stamp = publish(tmp_path, old)

        cached = await engine.run_source("globus", request.model_copy(update={"refresh": False}))
        assert fetches == [False]
        assert cached.cache_hit and cached.offers[0].cache_hit
        assert cached.offers[0].nutrition.protein == 5
        assert cached.offers[0].metrics["nutrition_observation"]["observed_at"] == label_stamp
        assert_trade_unchanged(cached.offers[0], first.offers[0])
        assert prices(engine) == history_before
        assert engine.price_history.path.read_bytes() == history_bytes
        assert next(iter(engine.results.values()))[1].offers[0].nutrition.basis == "unknown"

        fresh = await engine.run_source("globus", request)
        assert fetches == [False, False] and not fresh.cache_hit
        assert fresh.offers[0].nutrition.protein == 5
        assert_trade_unchanged(fresh.offers[0], first.offers[0])
        assert prices(engine) == history_before
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_globus_cache_separates_card_permission_while_reusing_the_same_product_label(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    old = saved_offer()
    fetches = source_fixture(monkeypatch, engine, old)
    label_stamp = publish(tmp_path, old)
    request = SearchRequest(query="какао", sources=["globus"], refresh=False)
    try:
        public = await engine.run_source("globus", request)
        card = await engine.run_source("globus", request.model_copy(update={"allow_loyalty": True}))
        again_public = await engine.run_source("globus", request)
        again_card = await engine.run_source("globus", request.model_copy(update={"allow_loyalty": True}))
        assert fetches == [False, True]
        assert len(engine.results) == 2
        for result in (public, again_public):
            row = result.offers[0]
            assert row.price_rub == 389.99 and row.requires_loyalty is False
            assert row.price_condition == "Без карты" and row.regular_price_rub is None
        for result in (card, again_card):
            row = result.offers[0]
            assert row.price_rub == 369.99 and row.requires_loyalty is True
            assert row.price_condition == "По карте" and row.regular_price_rub == 389.99
        for result in (public, card, again_public, again_card):
            assert result.offers[0].nutrition.protein == 5
            assert result.offers[0].observed_at == old.observed_at
            assert result.offers[0].metrics["nutrition_observation"]["observed_at"] == label_stamp
        assert again_public.cache_hit and again_card.cache_hit
        assert {price for _, _, price in prices(engine)} == {389.99, 369.99}
    finally:
        await engine.transport.close()


def install_search_product_route(app, engine):
    # Importing grocery.server constructs its hardcoded .runtime. Compile only
    # its actual pure read handler, using the isolated engine and normal ASGI.
    path = Path(__file__).resolve().parents[1] / "grocery" / "server.py"
    tree = ast.parse(path.read_text())
    handler = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "product_details")
    handler.decorator_list = []
    module = ast.fix_missing_locations(ast.Module(body=[handler], type_ignores=[]))
    namespace = {"__package__": "grocery", "engine": engine, "HTTPException": HTTPException}
    exec(compile(module, str(path), "exec"), namespace)
    app.get("/api/search/{search_id}/product")(namespace["product_details"])


@pytest.mark.asyncio
async def test_saved_list_and_detail_do_not_restore_an_unresolved_variants_cached_fields(tmp_path):
    engine = Engine(tmp_path)
    old = saved_offer().model_copy(update={
        "name": "Кофе чёрный, в ассортименте, 200мл", "amount": 200, "amount_unit": "ml",
        "nutrition": Nutrition(basis="100g", kcal=2),
    })
    request = SearchRequest(query="кофе", sources=["globus"])
    engine.shopping.write("lists", "saved", {
        "id": "saved", "name": "Сохранённое", "request": request.model_dump(),
        "items": [{"id": "one", "offer": old.model_dump(), "quantity": 1, "selected": True}]})
    media = list_workflow.Media(engine)
    media.save(old, {"id": old.id, "name": old.name, "nutrition": old.nutrition.model_dump(),
                     "images": ["https://image.globus.ru/mobile/coffee.jpg"]})
    before = engine.shopping.path.read_bytes()
    app = FastAPI()
    list_workflow.install(app, engine)
    try:
        async with httpx.AsyncClient(base_url="http://local", transport=httpx.ASGITransport(app=app)) as client:
            row, = (await client.get("/api/lists/saved")).raise_for_status().json()["items"]
            assert row["selected"] and row["offer"]["price_rub"] == old.price_rub
            assert row["offer"]["nutrition"]["basis"] == "unknown"
            assert row["nutrition_summary"]["label"]["basis"] == "unknown"
            assert row["photo_status"] == "photo_missing"
            item = (await client.get("/api/lists/saved/items/one/detail")).raise_for_status().json()
            assert item["product"]["nutrition"]["basis"] == "unknown"
            assert item["content"]["images"] == []
        assert engine.shopping.path.read_bytes() == before
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_current", [False, True])
async def test_later_label_publication_projects_into_saved_routes_without_rewriting_storage(
        tmp_path, monkeypatch, has_current):
    engine = Engine(tmp_path)
    old = saved_offer()
    source_fixture(monkeypatch, engine, old)
    request = SearchRequest(query="какао", sources=["globus"])
    result = await engine.run_source("globus", request)
    search_id = engine._save_snapshot(request, [result])
    snapshot = engine._get_snapshot(search_id)
    snapshot_before = [row.model_dump_json() for row in snapshot.results]
    variant = old.model_copy(deep=True, update={"name": TITLE.replace("480г", "800г"), "amount": 800})
    engine.shopping.write("lists", "saved", {
        "id": "saved", "name": "Сохранённое", "request": request.model_dump(),
        "items": [{"id": "one", "offer": old.model_dump(), "quantity": 1, "selected": False, "purchased": True},
                  {"id": "other-pack", "offer": variant.model_dump(), "quantity": 1, "selected": False, "purchased": True}]})
    app = FastAPI()
    wishlist_jobs = wishlist.install(app, engine)
    wishes = app.state.wishlist
    token = wishes.register("saved", [old.model_dump()], "Сохранённое")
    key = wishlist.key_of(old.model_dump())
    wishes.import_selection("saved", token, [key], 1)
    current = old.model_copy(deep=True, update={"price_rub": 399.99, "observed_at": stamp(9)})
    if has_current:
        wishes.update_check(key, current.model_dump(), "refreshed", current.observed_at)
    choice_before = wishes.view()["items"][0]
    list_workflow.install(app, engine)
    install_search_product_route(app, engine)
    media_calls = []
    async def conflicting_media(self, offer):
        media_calls.append(offer.id)
        return {"nutrition": Nutrition(basis="100g", kcal=999, protein=1).model_dump(), "sections": []}
    monkeypatch.setattr(list_workflow.Media, "detail", conflicting_media)
    stored = {path: path.read_bytes() for path in
              (engine.shopping.path, wishes.path, engine.price_history.path)}
    try:
        label_stamp = publish(tmp_path, old)
        async with httpx.AsyncClient(base_url="http://local", transport=httpx.ASGITransport(app=app)) as client:
            response = await client.get(f"/api/search/{search_id}/product", params={"source": "globus", "offer_id": old.id})
            assert response.status_code == 200
            product = Offer.model_validate(response.json()["product"])
            assert product.nutrition.protein == 5
            assert_trade_unchanged(product, old)

            response = await client.get("/api/lists/saved")
            assert response.status_code == 200
            one, other = response.json()["items"]
            assert other["offer"] == variant.model_dump()
            assert one["offer"]["nutrition"]["protein"] == 5
            assert one["offer"]["observed_at"] == one["offer"]["stock_observed_at"] == old.observed_at
            assert one["offer"]["price_rub"] == 389.99 and one["price_fresh"] is False
            assert one["selected"] is False and one["purchased"] is True
            summary = one["nutrition_summary"]
            assert summary["package_kcal"] == 1776 and summary["fiber_status"] == "unknown"
            assert summary["observation"] == {"scope": LABEL_SCOPE, "source_url": LABEL_SOURCE_URL,
                                                "observed_at": label_stamp, "cache_hit": True}

            response = await client.get("/api/lists/saved/items/one/detail")
            assert response.status_code == 200
            assert response.json()["product"]["nutrition"]["kcal"] == 370
            assert response.json()["nutrition"]["observation"]["observed_at"] == label_stamp
            assert media_calls == [SKU]

            response = await client.get("/api/wishlist")
            assert response.status_code == 200
            wish = response.json()["items"][0]
            projected = Offer.model_validate(wish["current"] if has_current else wish["original"])
            assert projected.nutrition.protein == 5
            assert_trade_unchanged(projected, current if has_current else old)
            assert wish["selected_offer"] == old.model_dump()
            assert wish["recommendation_eligible"] is False
            assert wish["disposition"] == "wishlist" and wish["version"] == choice_before["version"]

        assert [row.model_dump_json() for row in snapshot.results] == snapshot_before
        assert all(path.read_bytes() == before for path, before in stored.items())
        with sqlite3.connect(engine.shopping.path) as db:
            assert db.execute("SELECT count(*) FROM list_history").fetchone()[0] == 0
    finally:
        for value in app.state._state.values():
            if isinstance(value, SearchJobs):
                await value.close()
        await wishlist_jobs.close()
        await engine.transport.close()
