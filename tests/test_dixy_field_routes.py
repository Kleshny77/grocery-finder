"""Use the published exact fields through the normal search and wishlist paths."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from grocery import dixy_field_store, wishlist
from grocery.dixy_field_store import DixyProductFields
from grocery.engine import Engine
from grocery.models import Nutrition, Offer, SearchRequest, SourceResult, Store
from tests.test_globus_label_routes import install_search_product_route, prices, stamp


ARTICLE = "2000001001"
PRODUCT_ID = "91001"
TITLE = "Творог контрольный 5%, 450 г"
URL = f"https://dixy.ru/product/tvorog-kontrolnyy-{ARTICLE}/"
PHOTO = "https://dixy.ru/upload/iblock/test/example.webp"
STORE = Store(id="1291", name="Дикси", address="Москва, Контрольная улица, 9",
              latitude=55.8, longitude=37.7, distance_m=50)
NUTRITION = Nutrition(basis="100g", kcal=121, protein=16, fat=0, carbs=3)


@pytest.fixture(autouse=True)
def forbid_retailer_traffic(monkeypatch):
    send = httpx.AsyncClient.send

    async def local_only(client, request, *args, **kwargs):
        assert request.url.host == "local", "This fixture must not call a retailer"
        return await send(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", local_only)


def original_offer(channel="direct", **changes):
    method = "dixy_http_address_card" if channel == "direct" else "native_store_directory_and_product_address"
    values = {
        "id": PRODUCT_ID, "source": "dixy", "sales_channel": channel, "name": TITLE,
        "url": URL, "store": STORE, "store_context_verified": True, "fulfillment": "pickup",
        "price_context_method": method, "price_rub": 199.99, "price_condition": "Без карты",
        "price_basis": "package", "amount": 450, "amount_unit": "g", "observed_at": stamp(10),
        "stock": None, "availability": "unknown", "metrics": {"catalog_read": {"network_index_article": ARTICLE}},
    }
    return Offer(**(values | changes))


def publish(runtime, offer, *, days=1, nutrition=NUTRITION, address_label=None):
    observed_at = stamp(days)
    photo_checked = (datetime.fromisoformat(observed_at) + timedelta(minutes=2)).astimezone(timezone.utc).isoformat()
    photo = {"state": "working", "url": PHOTO, "mime": "image/webp", "sha256": "a" * 64, "checked_at": photo_checked}
    anchors = {ARTICLE: {"product_id": PRODUCT_ID, "title": TITLE, "url": URL,
                         "address_observed_at": offer.observed_at, "price_observed_at": offer.observed_at}}
    if days > 10:
        anchors[ARTICLE]["address_observed_at"] = anchors[ARTICLE]["price_observed_at"] = stamp(days + 1)
    if address_label is not None:
        anchors[ARTICLE]["address_nutrition"] = address_label.model_dump(exclude_none=True)
    observations = {ARTICLE: {
        "identity": {"article": ARTICLE, "product_id": PRODUCT_ID, "source_url": URL},
        "exact_name": TITLE, "status": "verified", "observed_at": observed_at,
        "nutrition": nutrition.model_dump(exclude_none=True), "photo": photo,
    }}
    return DixyProductFields(runtime).publish(anchors, observations), observed_at, photo


def source_fixture(monkeypatch, engine, *rows):
    fetches = []

    async def fetch(source, request):
        assert source == "dixy"
        fetches.append(source)
        method = "api" if rows[0].sales_channel == "direct" else "native_browser"
        return SourceResult(source=source, status="partial", read_method=method,
                            offers=[row.model_copy(deep=True) for row in rows], observed_at=rows[0].observed_at)

    monkeypatch.setattr(engine, "_fetch_source", fetch)
    return fetches


def store_card(can_buy, *, address=STORE.address):
    return {'id':PRODUCT_ID, 'url':URL, 'title':TITLE, 'priceSimple':'199.99',
            'canBuy':can_buy, 'store':{'storeAddress':address}, '_network_article':ARTICLE,
            '_observed_at':stamp(0), '_evidence':'https://dixy.ru/ajax/json.php'}


@pytest.mark.asyncio
@pytest.mark.parametrize(('can_buy','state'),[(True,'buyable'),(False,'not_buyable')])
async def test_dixy_site_purchase_is_displayed_separately_from_shelf_stock(tmp_path, monkeypatch, can_buy, state):
    from grocery.dixy import Dixy

    engine = Engine(tmp_path)
    request = SearchRequest(query='творог', sources=['dixy'],location={
        'address':STORE.address,'latitude':STORE.latitude,'longitude':STORE.longitude,'radius_m':100})
    offers, _, _ = Dixy.parse_offers(STORE, request, [store_card(can_buy)])
    original, = offers
    original.sales_channel = 'dixy_web_store'
    fetches = source_fixture(monkeypatch, engine, original)
    app = FastAPI()
    jobs = wishlist.install(app, engine)
    install_search_product_route(app, engine)
    try:
        comparison = await engine.search(request)
        ranked, = [item for group in comparison['groups'].values() for item in group if item['id']==PRODUCT_ID]
        signal = ranked['metrics']['catalog_availability']
        assert signal['state'] == state and signal['fresh']
        assert signal['observed_at'] == original.observed_at and signal['physical_stock_verified'] is False
        assert ranked['availability'] == 'unknown' and ranked['stock'] is None
        report_id = 'dixy-purchase-proof'
        wishes = app.state.wishlist
        token = wishes.register(report_id, [original.model_dump()], 'Творог')
        key = wishlist.key_of(original.model_dump())
        wishes.import_selection(report_id, token, [key], 1)
        async with httpx.AsyncClient(base_url='http://local', transport=httpx.ASGITransport(app=app)) as api:
            url = f"/api/search/{comparison['search_id']}/product"
            read = (await api.get(url, params={'source':'dixy','offer_id':PRODUCT_ID})).raise_for_status().json()
            assert read['catalog_availability'] == signal
            picked, = (await api.get('/api/wishlist')).raise_for_status().json()['items']
            assert picked['disposition'] == 'wishlist'
            assert picked['observation']['catalog_availability']['state'] == state
            assert picked['observation']['availability_observation']['state'] == 'unknown'
        assert fetches == ['dixy']
    finally:
        await jobs.close()
        await engine.transport.close()


def test_dixy_site_purchase_keeps_its_own_time_and_exact_store_identity():
    from grocery.dixy import Dixy
    from grocery.offer_state import catalog_availability_observation, catalog_order_unavailable

    offers, _, _ = Dixy.parse_offers(STORE,SearchRequest(query='творог'),[store_card(False)])
    offer, = offers
    original = offer.model_dump()
    assert catalog_order_unavailable(catalog_availability_observation(original)) is False
    after = datetime.fromisoformat(offer.observed_at) + timedelta(seconds=301)
    changed_price = original | {'price_rub':100, 'observed_at':after.isoformat()}
    stale = catalog_availability_observation(changed_price,as_of=after)
    assert stale['fresh'] is False and stale['observed_at'] == offer.observed_at
    assert not catalog_availability_observation(original | {'cache_hit':True})['fresh']
    assert not catalog_availability_observation(original,check_status='network_blocked')['fresh']
    wrong_address = original | {'store':{**original['store'],'address':'Москва, Контрольная улица, 4'}}
    wrong_article = original | {'url':URL.replace(ARTICLE,'2000001002')}
    for rejected in (wrong_address, wrong_article, original | {'sales_channel':'edadeal'},
                     original | {'fulfillment':'delivery_candidate'}, original | {'store_context_verified':False}):
        assert catalog_availability_observation(rejected) is None

    saved = original_offer('dixy_web_store', metrics={'catalog_read':{'website_buyable':True}})
    legacy = catalog_availability_observation(saved.model_dump())
    assert legacy['state'] == 'buyable' and not legacy['fresh']
    for invalid_flag in ('true', 1, None):
        offers, _, _ = Dixy.parse_offers(STORE,SearchRequest(query='творог'),[store_card(invalid_flag)])
        assert catalog_availability_observation(offers[0].model_dump()) is None


def assert_fields(offer, label_stamp, proof):
    assert offer.nutrition == NUTRITION
    observation = offer.metrics["nutrition_observation"]
    assert observation == {"scope": "dixy_product_label", "source_url": URL,
                            "observed_at": label_stamp, "cache_hit": True}
    photo = offer.metrics["product_photo"]
    assert photo["images"] == [PHOTO] and photo["sku"] == PRODUCT_ID
    assert photo["verification"] == proof


def assert_trade_unchanged(current, original):
    ignored = {"nutrition", "metrics", "cache_hit"}
    assert current.model_dump(exclude=ignored) == original.model_dump(exclude=ignored)
    assert {key: value for key, value in current.metrics.items()
            if key not in {"nutrition_observation", "product_photo"}} == original.metrics


@pytest.mark.asyncio
@pytest.mark.parametrize("old_url_still_listed", [False, True])
async def test_dixy_search_retains_current_photo_urls_and_only_reuses_matching_proof(
        tmp_path, monkeypatch, old_url_still_listed):
    from grocery.product_media import attach_photo

    engine = Engine(tmp_path)
    original = original_offer(observed_at=stamp(0))
    changed = PHOTO.replace('example.webp','update.webp')
    candidates = [changed, PHOTO] if old_url_still_listed else [changed]
    attach_photo(original, PRODUCT_ID, TITLE, candidates, original.observed_at)
    source_fixture(monkeypatch, engine, original)
    try:
        published, _, proof = publish(tmp_path, original_offer())
        assert published == 1
        outcome = await engine.run_source('dixy', SearchRequest(query='творог', sources=['dixy'], refresh=True))
        product, = outcome.offers
        photo = product.metrics['product_photo']
        assert photo['images'] == candidates and photo['observed_at'] == original.observed_at
        assert photo.get('verification') == (proof if old_url_still_listed else None)
        assert product.nutrition == NUTRITION
        assert product.price_rub == original.price_rub and product.observed_at == original.observed_at
    finally:
        await engine.transport.close()


@pytest.mark.parametrize('kcal, retain_previous', [(100,False),(121,True)])
def test_dixy_publication_keeps_an_older_full_label_only_when_new_partial_label_agrees(
        tmp_path, monkeypatch, kcal, retain_previous):
    original = original_offer()
    store = DixyProductFields(tmp_path)
    saved, full_stamp, _ = publish(tmp_path, original, days=2)
    assert saved == 1
    before, = store.apply_offers([original])
    assert before.nutrition == NUTRITION

    partial = Nutrition(basis="100g", kcal=kcal)
    saved, label_stamp, photo = publish(tmp_path, original, nutrition=partial)
    assert saved == 1
    after, = store.apply_offers([before])
    assert after.nutrition == (NUTRITION if retain_previous else partial)
    assert after.metrics["nutrition_observation"]["observed_at"] == (full_stamp if retain_previous else label_stamp)
    assert after.metrics['product_photo']['verification'] == photo
    assert_trade_unchanged(after, original)

    monkeypatch.setattr(dixy_field_store, 'FIELD_MAX_AGE', 36 * 3600)
    without_expired, = store.apply_offers([after])
    assert without_expired.nutrition == partial
    assert without_expired.metrics['nutrition_observation']['observed_at'] == label_stamp


@pytest.mark.asyncio
@pytest.mark.parametrize(('inline', 'related_url', 'archived'), [
    (Nutrition(basis='100g', kcal=121), True, True),
    (Nutrition(basis='100g', kcal=100), True, False),
    (Nutrition(basis='100ml', kcal=121), True, False),
    (Nutrition(basis='100g', fiber=2), True, False),
    (Nutrition(basis='100g', kcal=121), False, False),
    (Nutrition(basis='100g', kcal=121, protein=15, fat=0, carbs=3), True, False),
])
async def test_dixy_search_retains_verified_label_only_when_fresh_partial_label_agrees(
        tmp_path, monkeypatch, inline, related_url, archived):
    engine = Engine(tmp_path)
    observed_at = stamp(0)
    observation = {'scope':'general_product_detail', 'source_url':URL if related_url else URL + 'other/',
                   'observed_at':observed_at, 'cache_hit':False}
    original = original_offer(nutrition=inline, observed_at=observed_at)
    original.metrics['nutrition_observation'] = observation
    source_fixture(monkeypatch, engine, original)
    try:
        applied, archived_at, _ = publish(tmp_path, original_offer(), days=1)
        assert applied == 1
        result = await engine.run_source('dixy', SearchRequest(query='творог', sources=['dixy'], refresh=True))
        offer, = result.offers
        assert offer.nutrition == (NUTRITION if archived else inline)
        verified = offer.metrics['nutrition_observation']
        assert (verified['cache_hit'], verified['observed_at']) == (archived, archived_at if archived else observed_at)
        assert offer.price_rub == original.price_rub and offer.observed_at == observed_at
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["direct", "dixy_web_store"])
async def test_dixy_search_projects_exact_fields_into_fresh_and_cached_offers(tmp_path, monkeypatch, channel):
    engine = Engine(tmp_path)
    original = original_offer(channel)
    fetches = source_fixture(monkeypatch, engine, original)
    request = SearchRequest(query="творог", sources=["dixy"], refresh=True)
    cached_request = request.model_copy(update={"refresh": False})
    try:
        initial = await engine.run_source("dixy", request)
        assert initial.offers[0].nutrition.basis == "unknown"
        initial_prices = prices(engine)
        assert len(initial_prices) == 1
        published, label_stamp, proof = publish(tmp_path, original)
        assert published == 1

        cached = await engine.run_source("dixy", cached_request)
        assert fetches == ["dixy"] and cached.cache_hit and cached.offers[0].cache_hit
        assert_fields(cached.offers[0], label_stamp, proof)
        assert_trade_unchanged(cached.offers[0], initial.offers[0])
        assert next(iter(engine.results.values()))[1].offers[0].nutrition.basis == "unknown"

        fresh = await engine.run_source("dixy", request)
        assert fetches == ["dixy", "dixy"] and not fresh.cache_hit and not fresh.offers[0].cache_hit
        assert_fields(fresh.offers[0], label_stamp, proof)
        assert_trade_unchanged(fresh.offers[0], initial.offers[0])
        assert prices(engine) == initial_prices

        comparison = await engine.search(cached_request)
        ranked, = [item for group in comparison["groups"].values() for item in group if item["id"] == PRODUCT_ID]
        assert ranked["metrics"]["product_photo"]["verification"] == proof
        assert ranked["metrics"]["nutrition_observation"]["observed_at"] == label_stamp
        assert ranked["observed_at"] == original.observed_at and ranked["price_rub"] == original.price_rub
        assert fetches == ["dixy", "dixy"]
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_dixy_search_does_not_restore_fields_for_a_different_identity_or_unverified_channel(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    original = original_offer()
    alternatives = [
        original_offer(name=TITLE.replace("450 г", "500 г"), amount=500),
        original_offer(id="91002"),
        original_offer(url="https://dixy.ru/product/tvorog-kontrolnyy-2000001002/"),
        original_offer(store_context_verified=False),
        original_offer(fulfillment="delivery_candidate"),
    ]
    source_fixture(monkeypatch, engine, original, *alternatives)
    try:
        published, label_stamp, proof = publish(tmp_path, original)
        assert published == 1
        result = await engine.run_source("dixy", SearchRequest(query="творог", sources=["dixy"], refresh=True))
        exact, *others = result.offers
        assert_fields(exact, label_stamp, proof)
        assert len(others) == len(alternatives)
        for projected, original_variant in zip(others, alternatives, strict=True):
            assert projected.nutrition.basis == "unknown"
            assert "nutrition_observation" not in projected.metrics and "product_photo" not in projected.metrics
            assert_trade_unchanged(projected, original_variant)
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_dixy_search_does_not_use_expired_archived_fields_for_a_fresh_price(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    original = original_offer()
    source_fixture(monkeypatch, engine, original)
    try:
        publish(tmp_path, original, days=400)
        result = await engine.run_source("dixy", SearchRequest(query="творог", sources=["dixy"], refresh=True))
        offer, = result.offers
        assert offer.nutrition.basis == "unknown"
        assert "nutrition_observation" not in offer.metrics and "product_photo" not in offer.metrics
        assert_trade_unchanged(offer, original)
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_dixy_new_product_fields_appear_in_existing_snapshot_and_wishlist(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    original = original_offer("dixy_web_store")
    fetches = source_fixture(monkeypatch, engine, original)
    request = SearchRequest(query="творог", sources=["dixy"])
    app = FastAPI()
    jobs = wishlist.install(app, engine)
    install_search_product_route(app, engine)
    try:
        previously_fetched = await engine.run_source("dixy", request)
        assert previously_fetched.offers[0].nutrition.basis == "unknown"
        search_id = engine._save_snapshot(request, [previously_fetched])
        snapshot_before = [row.model_dump_json() for row in engine._get_snapshot(search_id).results]
        wishes = app.state.wishlist
        report_id = "saved-dixy"
        token = wishes.register(report_id, [original.model_dump()], "Творог")
        key = wishlist.key_of(original.model_dump())
        wishes.import_selection(report_id, token, [key], 1)
        current = original.model_copy(update={"price_rub": 219.99, "observed_at": stamp(9)})
        wishes.update_check(key, current.model_dump(), "refreshed", current.observed_at)
        before = wishes.path.read_bytes()

        published, label_stamp, proof = publish(tmp_path, original)
        assert published == 1
        comparison = engine.get_search_result(search_id)
        ranked, = [item for group in comparison["groups"].values() for item in group if item["id"] == PRODUCT_ID]
        assert ranked["metrics"]["product_photo"]["verification"] == proof
        assert ranked["metrics"]["nutrition_observation"]["observed_at"] == label_stamp
        async with httpx.AsyncClient(base_url="http://local", transport=httpx.ASGITransport(app=app)) as api:
            response = await api.get(f"/api/search/{search_id}/product", params={"source": "dixy", "offer_id": PRODUCT_ID})
            product = Offer.model_validate(response.raise_for_status().json()["product"])
            assert_fields(product, label_stamp, proof)
            assert_trade_unchanged(product, original)
            wish, = (await api.get("/api/wishlist")).raise_for_status().json()["items"]
            projected = Offer.model_validate(wish["current"])
            assert_fields(projected, label_stamp, proof)
            assert_trade_unchanged(projected, current)
            assert wish["selected_offer"] == original.model_dump()

        assert wishes.path.read_bytes() == before
        assert [row.model_dump_json() for row in engine._get_snapshot(search_id).results] == snapshot_before
        assert fetches == ["dixy"]
    finally:
        await jobs.close()
        await engine.transport.close()


def test_dixy_new_published_range_survives_reload_and_displaces_older_scalar(tmp_path):
    original = original_offer()
    assert publish(tmp_path, original, days=2)[0] == 1
    ranged = Nutrition(basis='100g',kcal=121,protein=16,carbs=3,ranges={'fat':[2,5]})
    saved, label_stamp, _ = publish(tmp_path, original, nutrition=ranged)
    assert saved == 1
    reopened, = DixyProductFields(tmp_path).apply_offers([original])
    assert reopened.nutrition == ranged and reopened.nutrition.fat is None
    assert reopened.metrics['nutrition_observation']['observed_at'] == label_stamp
    assert_trade_unchanged(reopened, original)
