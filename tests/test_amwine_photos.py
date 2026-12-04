import pytest

from grocery import amwine
from grocery.budget import Budget, current_budget
from grocery.engine import Engine
from grocery.models import now
from grocery.product_media import saved_photo
from tests.test_amwine_category import AmwineCategoryAPI, PRICE_SCOPE, category_request, saved_passes
from tests.test_magnolia_category import category_api


FIRST_PHOTO = "/upload/iblock/abc/first.png"
SECOND_PHOTO = "/upload/resize_cache/iblock/def/920_920_1/second.png"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["unique", "shared_url", "shared_bytes", "without_budget"])
async def test_amwine_card_photo_validation_keeps_prices_and_exact_no_price_media(
        tmp_path, monkeypatch, shape):
    source = AmwineCategoryAPI()
    source.card_prices["002"] = 0
    source.card_availability["002"] = "https://schema.org/OutOfStock"
    monkeypatch.setattr(amwine, "BudgetClient", source.client)
    parse_product = amwine.product_from_html
    requested = []

    def product_with_media(html):
        card = parse_product(html)
        images = {"001": [FIRST_PHOTO], "002": {"url": FIRST_PHOTO if shape == "shared_url" else SECOND_PHOTO},
                  "003": "https://example.com/upload/iblock/ace/outside.png"}
        return {**card, "image": images[card["sku"]]}

    async def verify(client, source_id, url):
        assert source_id == "amwine"
        requested.append(url)
        current_budget.get().consume()
        digest = "a" if shape == "shared_bytes" or url.endswith(FIRST_PHOTO) else "b"
        return {"state": "working", "url": url, "mime": "image/png", "sha256": digest * 64, "checked_at": now()}

    monkeypatch.setattr(amwine, "product_from_html", product_with_media)
    monkeypatch.setattr(amwine, "verify_photo", verify)
    engine = Engine(tmp_path)
    token = current_budget.set(Budget(8 if shape == "without_budget" else 10))
    try:
        response = await engine.search(category_request())
        result, = engine._get_snapshot(response["search_id"]).results
        assert source.cards == ["001", "002", "003"]
        cards = saved_passes(tmp_path)[PRICE_SCOPE]["sku_card_observations"]
        assert cards["002"]["published_availability"] == "out_of_stock"
        assert cards["002"]["name"] == "Шоколад 002 100 г"
        assert "photo_candidate" not in cards["003"]
        priced = {offer.metrics["catalog_read"]["retailer_article"]: offer for offer in result.offers}
        assert {article: offer.price_rub for article,offer in priced.items()} == {"001": 99, "003": 119}
        unique = shape == "unique"
        if shape in ("unique", "shared_bytes"):
            assert requested == [amwine.BASE+FIRST_PHOTO, amwine.BASE+SECOND_PHOTO]
            assert cards["002"]["photo"]["url"] == amwine.BASE+SECOND_PHOTO
        else:
            assert requested == []
        assert bool(saved_photo(priced["001"])) == unique
        async with category_api(engine) as client:
            payload = (await client.get("/api/catalog-progress")).raise_for_status().json()
        row, = [row for row in payload["passes"] if row["source"] == "amwine" and row["scope"] == PRICE_SCOPE]
        fields = row["catalog_field_coverage"]
        assert fields["working_photo"] == {"confirmed": 2 if unique else 0, "total": 3}
        assert fields["price"] == {"confirmed": 2, "total": 3}
        assert fields["nutrition"]["confirmed"] == 0
        assert fields["complete_card"]["confirmed"] == 0
    finally:
        current_budget.reset(token)
        await engine.transport.close()
