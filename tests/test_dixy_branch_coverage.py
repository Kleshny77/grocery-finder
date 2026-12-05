from datetime import datetime, timedelta, timezone

import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.dixy_field_store import DixyProductFields
from grocery.dixy_progress import ANCHOR_SCOPE, PRICE_CONTEXT
from grocery.engine import Engine
from tests.test_magnolia_category import category_api


STORE = {"id": "1604", "name": "Дикси", "address": "Москва, Контрольная улица, д. 2",
         "latitude": 55.75, "longitude": 37.6}
OTHER_ADDRESS = STORE | {"address": "Москва, Контрольная улица, д. 99"}
HTTP = "dixy_http_store"
WEB = "dixy_web_store"


def variant(article, grams, buyable=None):
    return {"sku": article, "product_id": str(90000 + int(article)), "exact_name": f"Творог {grams} г",
            "url": f"https://dixy.ru/product/tvorog-{article}/", "website_buyable": buyable}


def save_pass(progress, query, observed, *, cards, prices=(), index_only=(), store=STORE, channel=HTTP,
              sku_categories=None):
    sales_channel, price_context_method = PRICE_CONTEXT[channel]
    addressed = {card["sku"]: card | {"store_id": store["id"], "store_address": store["address"],
                                      "observed_at": observed.isoformat()} for card in cards}
    published_prices = {}
    for product, price_time in prices:
        price = {"id": product["product_id"], "name": product["exact_name"], "url": product["url"],
                 "price_rub": 80, "price_basis": "package", "price_audience": "public",
                 "sales_channel": sales_channel, "price_context_method": price_context_method}
        if price_time is not None:
            price["observed_at"] = price_time.isoformat()
        published_prices[product["sku"]] = price
    ids = sorted(addressed.keys() | published_prices.keys() | set(index_only))
    progress.record("dixy", store, channel, query, ids, scope=ANCHOR_SCOPE, total=len(ids),
                    observed_at=observed.timestamp(), complete=True, sku_prices=published_prices,
                    sku_card_observations=addressed, sku_categories=sku_categories)


@pytest.mark.asyncio
async def test_dixy_branch_coverage_combines_exact_variants_and_preserves_channel_scope(tmp_path):
    clock = datetime.now(timezone.utc)
    older = clock - timedelta(hours=26)
    recent = clock - timedelta(minutes=5)
    later = clock - timedelta(minutes=2)
    future = clock + timedelta(hours=1)
    progress = CatalogProgress(tmp_path)

    original = variant("100", 180, True)
    changed_pack = variant("100", 250, False)
    undated = variant("101", 300)
    old = variant("102", 400, True)
    future_with_card = variant("103", 450)
    future_price_only = variant("104", 500)
    save_pass(progress, "творог", recent, cards=[original | {"website_buyable": False}, undated],
              prices=[(original, recent), (undated, None), (future_price_only, future)], index_only=["999"])
    save_pass(progress, "бананы", later, cards=[original], prices=[(original, later)])
    save_pass(progress, "йогурт", recent, cards=[changed_pack, future_with_card],
              prices=[(future_with_card, future)])
    save_pass(progress, "сырники", older, cards=[old], prices=[(old, older)])
    save_pass(progress, "ветчина", recent, cards=[original], prices=[(original, recent)], channel=WEB)
    save_pass(progress, "кефир", recent, cards=[original], prices=[(original, recent)], store=OTHER_ADDRESS)
    save_pass(progress, "молоко", recent, cards=[original], prices=[(original, recent)],
              store=STORE | {"id": "1291"})

    field_time = later.isoformat()
    url = original["url"]
    anchor = {"product_id": original["product_id"], "title": original["exact_name"], "url": url}
    observation = {
        "status": "verified", "observed_at": field_time, "exact_name": original["exact_name"],
        "identity": {"article": "100", "product_id": original["product_id"], "source_url": url},
        "nutrition": {"basis": "100g", "kcal": 118, "protein": 16, "fat": 5, "carbs": 2},
        "photo": {"state": "working", "url": "https://dixy.ru/upload/iblock/test/curd.png",
                  "mime": "image/png", "sha256": "a" * 64, "checked_at": field_time},
    }
    assert DixyProductFields(tmp_path).publish({"100": anchor}, {"100": observation}) == 1

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            response = (await api.get("/api/catalog-progress?dixy_store_id=1604")).raise_for_status().json()
            missing = (await api.get("/api/catalog-progress?dixy_store_id=5555")).raise_for_status().json()
    finally:
        await engine.transport.close()

    branches = response["dixy_branch_coverage"]
    assert len(branches) == 3
    by_scope = {(row["channel"], row["address"]): row for row in branches}
    http = by_scope[(HTTP, STORE["address"])]
    assert sorted(http["queries"]) == sorted(["творог", "бананы", "йогурт", "сырники"])
    assert http["overlapping_memberships"] == 1
    assert http["full_assortment_verified"] is False
    coverage = http["catalog_field_coverage"]
    assert coverage["assortment"] == {"confirmed": 5, "total": None, "total_basis": "unknown"}
    assert coverage["exact_name"] == {"confirmed": 5, "total": 5}
    assert coverage["price"] == {"confirmed": 2, "total": 5}
    assert http["dated_price_last_24h"] == {"confirmed": 1, "total": 5}
    assert coverage["nutrition"] == {"confirmed": 1, "total": 5, "bases": {"100g": 1, "100ml": 0}}
    assert coverage["working_photo"] == {"confirmed": 1, "total": 5}
    assert coverage["availability"] == {"confirmed": 0, "total": 5}
    assert http["website_buyability"] == {"buyable": 2, "not_buyable": 1, "unknown": 2}
    assert http["website_buyability_last_24h"] == {"buyable": 1, "not_buyable": 1, "unknown": 3}
    curd_pass, = [row for row in response["passes"] if row["source"] == "dixy" and row["channel"] == HTTP
                  and row["query"] == "творог" and row["store"]["id"] == STORE["id"]]
    assert curd_pass["catalog_field_coverage"]["price"] == {"confirmed": 1, "total": 2}

    web = by_scope[(WEB, STORE["address"])]
    other_address = by_scope[(HTTP, OTHER_ADDRESS["address"])]
    assert web["queries"] == ["ветчина"]
    assert other_address["queries"] == ["кефир"]
    for row in (web, other_address):
        assert row["overlapping_memberships"] == 0
        assert row["catalog_field_coverage"]["assortment"] == {"confirmed": 1, "total": None, "total_basis": "unknown"}
        assert row["dated_price_last_24h"] == {"confirmed": 1, "total": 1}
    assert missing["dixy_branch_coverage"] == []


@pytest.mark.asyncio
async def test_dixy_latest_address_price_distinguishes_hidden_weighted_and_unknown_from_history(tmp_path):
    clock = datetime.now(timezone.utc)
    old = clock - timedelta(hours=25)
    recent = clock - timedelta(minutes=5)
    latest = clock - timedelta(minutes=1)
    progress = CatalogProgress(tmp_path)
    hidden, missing, weighted, unknown, conflicted, current, stale = [
        variant(str(article), 180) | {'category_id':'12'} for article in range(100,107)
    ]
    history = [hidden, missing, weighted, unknown, conflicted]
    save_pass(progress, 'исходная проверка', recent, cards=history, prices=[(card,recent) for card in history])
    save_pass(progress, 'проверка карточек', latest, cards=[
        hidden | {'price_gap':'price_hidden'}, missing | {'price_gap':'numeric_price_missing'},
        weighted | {'price_gap':'weighted_price_unverified'}, unknown,
        conflicted | {'price_gap':'price_hidden'}, current,
    ], prices=[(current,latest)])
    save_pass(progress, 'противоречащая карточка', latest, cards=[conflicted], prices=[(conflicted,latest)])
    save_pass(progress, 'давняя цена', old, cards=[stale], prices=[(stale,old)])
    save_pass(progress, 'прежнее окно прямого канала', recent, cards=[hidden], prices=[(hidden,recent)], channel=WEB)

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            response = (await api.get('/api/catalog-progress?dixy_store_id=1604')).raise_for_status().json()
    finally:
        await engine.transport.close()

    http, web = sorted(response['dixy_branch_coverage'],key=lambda row:row['channel'])
    assert http['dated_price_last_24h']=={'confirmed':6,'total':7}
    assert http['latest_price_observation']=={'confirmed_last_24h':1,'total':7,'states':{
        'confirmed':2,'price_hidden':1,'numeric_price_missing':1,
        'weighted_price_unverified':1,'unverified':1,'conflicting':1}}
    category, = http['published_categories']
    assert category['latest_price_observation']==http['latest_price_observation']
    assert web['latest_price_observation']['confirmed_last_24h']==1


@pytest.mark.asyncio
async def test_dixy_photo_coverage_respects_each_address_card_and_latest_branch_photo(tmp_path):
    clock = datetime.now(timezone.utc)
    older = clock - timedelta(minutes=10)
    latest = clock - timedelta(minutes=2)
    progress = CatalogProgress(tmp_path)
    sku = variant("100", 180, True)
    old_photo = "https://dixy.ru/upload/iblock/test/old.webp"
    new_photo = "https://dixy.ru/upload/iblock/test/new.webp"
    save_pass(progress, "старое окно", older, cards=[sku | {"photo_candidates": [old_photo]}],
              prices=[(sku, older)])
    save_pass(progress, "новое окно", latest, cards=[sku | {"photo_candidates": [new_photo]}],
              prices=[(sku, latest)])

    anchor = {"product_id": sku["product_id"], "title": sku["exact_name"], "url": sku["url"]}
    observation = {"status": "verified", "observed_at": older.isoformat(), "exact_name": sku["exact_name"],
        "identity": {"article": sku["sku"], "product_id": sku["product_id"], "source_url": sku["url"]},
        "photo": {"state": "working", "url": old_photo, "mime": "image/webp", "sha256": "a" * 64,
                  "checked_at": older.isoformat()}}
    assert DixyProductFields(tmp_path).publish({sku["sku"]: anchor}, {sku["sku"]: observation}) == 1

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            response = (await api.get("/api/catalog-progress?dixy_store_id=1604")).raise_for_status().json()
    finally:
        await engine.transport.close()

    pass_photos = {row["query"]: row["catalog_field_coverage"]["working_photo"]["confirmed"]
                   for row in response["passes"] if row["source"] == "dixy"}
    assert pass_photos == {"старое окно": 1, "новое окно": 0}
    branch, = response["dixy_branch_coverage"]
    assert branch["catalog_field_coverage"]["working_photo"] == {"confirmed": 0, "total": 1}
    assert branch["catalog_field_coverage"]["price"] == {"confirmed": 1, "total": 1}


@pytest.mark.asyncio
async def test_dixy_branch_categories_require_latest_card_for_each_exact_variant(tmp_path):
    clock = datetime.now(timezone.utc)
    old = clock - timedelta(hours=26)
    recent = clock - timedelta(minutes=5)
    later = clock - timedelta(minutes=2)
    progress = CatalogProgress(tmp_path)

    original = variant("100", 180)
    changed_pack = variant("100", 250)
    missing_in_latest = variant("101", 300)
    conflicting = variant("102", 400)
    recategorized = variant("103", 450)
    legacy = variant("104", 500)
    tied_card = variant("105", 600)
    tied_price = variant("105", 650)

    save_pass(progress, "творог", old, cards=[original | {"category_id": "11", "category_name": "Старый раздел"}],
              prices=[(original, old)])
    save_pass(progress, "новая фасовка", recent, cards=[original | {"category_id": "11"}],
              prices=[(changed_pack, later)], sku_categories={"100": ["11"]})
    save_pass(progress, "первая подпись", recent, cards=[original | {"category_id": "11", "category_name": "Творог"}])
    save_pass(progress, "спорная подпись", recent, cards=[original | {"category_id": "11", "category_name": "Выпечка"}])
    save_pass(progress, "категория по старой карточке", recent,
              cards=[missing_in_latest | {"category_id": "14"}, recategorized | {"category_id": "15"}])
    save_pass(progress, "категория по новой карточке", later,
              cards=[missing_in_latest, recategorized | {"category_id": "16", "category_name": "Сырники"}],
              prices=[(recategorized, later)])
    save_pass(progress, "первая классификация", later, cards=[conflicting | {"category_id": "22"}])
    save_pass(progress, "вторая классификация", later, cards=[conflicting | {"category_id": "23"}])
    save_pass(progress, "старый журнал", recent, cards=[legacy], sku_categories={"104": ["39"]})
    save_pass(progress, "варианты в один момент", later, cards=[tied_card | {"category_id": "18"}],
              prices=[(tied_price, later)], sku_categories={"105": ["18"]})

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            response = (await api.get("/api/catalog-progress?dixy_store_id=1604")).raise_for_status().json()
    finally:
        await engine.transport.close()

    branch, = response["dixy_branch_coverage"]
    assert branch["catalog_field_coverage"]["assortment"] == {"confirmed": 6, "total": None, "total_basis": "unknown"}
    assert branch["category_membership"] == {"with_category": 2, "missing_category": 3,
                                             "conflicting_latest_category": 1, "category_tree_verified": False}
    categories = {entry["category_id"]: entry for entry in branch["published_categories"]}
    assert categories.keys() == {"11", "16"}
    assert "category_name" not in categories["11"]
    assert categories["16"]["category_name"] == "Сырники"
    for entry in categories.values():
        coverage = entry["catalog_field_coverage"]
        assert coverage["assortment"] == {"confirmed": 1, "total": None, "total_basis": "unknown"}
        assert coverage["exact_name"] == coverage["price"] == {"confirmed": 1, "total": 1}
    assert categories["11"]["dated_price_last_24h"] == {"confirmed": 0, "total": 1}
    assert categories["16"]["dated_price_last_24h"] == {"confirmed": 1, "total": 1}
