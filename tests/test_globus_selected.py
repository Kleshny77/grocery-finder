"""Replay public selected-store PDP shapes through the shared refresh entry point."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from grocery.models import SearchRequest, Store, now
from grocery.providers import Globus
from grocery.selected_refresh import refresh
from grocery.wishlist import Wishlist, key_of
from tests.test_globus_delivery import card_product
from tests.test_globus_weight_prices import fish


STORE = Store(id="5102", name="Глобус Лавка", address="Москва, Публичная улица, 1",
              latitude=55.76, longitude=37.62, distance_m=10)


class SelectedTransport:
    def __init__(self, runtime, products, *, fail=None, moved=False):
        self.runtime, self.products, self.fail, self.moved = runtime, products, fail or {}, moved
        self.calls, self.sessions = [], set()
        self.selected, self.reads = False, 0

    async def json(self, url, *, method="GET", headers=None, json=None, **options):
        self.sessions.add(headers["X-App-Id"])
        assert not any(key.lower() == "authorization" for key in headers)
        route = url.removeprefix(Globus.base)
        self.calls.append((route, method, deepcopy(json)))
        if route == "directories/stores":
            address = "Москва, Другой адрес, 99" if self.moved else STORE.address
            return {"data": {"stores": [{"id": int(STORE.id), "name": STORE.name, "full_addr": address,
                "location": {"latitude": STORE.latitude, "longitude": STORE.longitude}}]}}
        if route == "context" and method == "PATCH":
            assert json == {"context": {"purchase_method": 1, "store_id": int(STORE.id)}}
            self.selected = True
            return {"data": {}}
        if route == "context":
            return {"data": {"context": {"user_uuid": None, "purchase_method": 1,
                "store_id": (5017 if self.fail.get("post_drift") and self.reads else 5102) if self.selected else 5011}}}
        assert route == "catalog/pdp" and method == "POST" and self.selected and options["follow_redirects"] is False
        self.reads += 1
        sku = json["id"]
        if status := self.fail.get(sku):
            raise httpx.HTTPStatusError("fixture", request=httpx.Request("POST", url),
                                        response=httpx.Response(status))
        product = self.products[sku]
        assert json["url"] == product["url"]
        return {"data": {"product": deepcopy(product)}}


def saved_offer(row, *, card=False):
    reader = Globus(None)
    return reader.storefront_offer(row, STORE, now(), allow_loyalty=card, fulfillment="pickup")


def as_detail(row, **changes):
    import re
    title = row.get("name_optional", "") + " " + row.get("name_required", "")
    title = re.sub(r"(?<![, ]) (?=[0-9])", ", ", title)
    return {**row, "name": title.strip(), **changes}


def req():
    return SearchRequest(query="Желаемое", sources=["globus"], allow_loyalty=True)


async def run(transport, offers):
    engine = SimpleNamespace(transport=transport, search_lock=asyncio.Lock())
    return (await refresh(engine, offers, req()))["items"]


@pytest.mark.asyncio
async def test_selected_saved_price_and_unit_are_rechecked_without_repricing_no_card(tmp_path):
    weighted, fixed = fish(), card_product()
    weighted_offer, fixed_offer = saved_offer(weighted), saved_offer(fixed)
    details = {
        weighted["id"]: as_detail(weighted, state_id=1, active=True),
        fixed["id"]: as_detail(fixed, state_id=1,
                              food_energy={"energy": "391", "protein": "5.3", "fat": "2.8", "carbohydrate": "83"}),
    }
    transport = SelectedTransport(tmp_path, details)
    first, second = await run(transport, [weighted_offer, fixed_offer])
    assert [row["status"] for row in (first, second)] == ["refreshed", "refreshed"]
    assert first["current"]["price_rub"] == pytest.approx(799.9)
    assert first["current"]["price_basis"] == "kg" and first["current"]["stock"] is None
    assert first["observation"]["catalog_availability"]["state"] == "available"
    assert second["current"]["price_rub"] == pytest.approx(389.99) and not second["current"]["requires_loyalty"]
    assert second["current"]["nutrition"]["protein"] == 5.3
    assert len(transport.sessions) == 1
    assert [route for route, *_ in transport.calls] == [
        "directories/stores", "context", "context", "context", "catalog/pdp", "catalog/pdp", "context"]
    assert all(row["current"]["evidence_urls"][-1].endswith("/catalog/pdp") for row in (first, second))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected",[
    ("price_basis_missing", "unconfirmed"), ("post_drift", "context_changed"),
    ("moved", "context_changed"), ("404", "product_page_missing"), ("403", "network_blocked"),
])
async def test_incomplete_or_unbound_selected_read_never_copies_stale_terms(tmp_path, failure, expected):
    fixed = card_product()
    detail = as_detail(fixed, state_id=1)
    if failure == "price_basis_missing":
        detail.update(unit_price_text="1 ", unit_basket_text="")
    errors = {fixed["id"]: int(failure)} if failure.isdigit() else {failure: True}
    transport = SelectedTransport(tmp_path, {fixed["id"]: detail}, fail=errors, moved=failure == "moved")
    current, = await run(transport, [saved_offer(fixed)])
    assert current["current"] is None and current["status"] == expected


@pytest.mark.asyncio
async def test_refusal_prevents_a_second_batch_in_the_same_refresh(tmp_path):
    fixed = card_product()
    saved = saved_offer(fixed)
    transport = SelectedTransport(tmp_path, {}, fail={fixed["id"]: 429})
    rows = await run(transport, [saved] * 21)
    assert len(rows) == 21 and all(row["status"] == "network_blocked" for row in rows)
    assert transport.reads == 1 and len(transport.sessions) == 1


@pytest.mark.asyncio
async def test_explicit_storefront_loss_of_selected_card_offer_uses_online_evidence(tmp_path):
    fixed = card_product()
    original = saved_offer(fixed, card=True).model_dump()
    wishes = Wishlist(tmp_path)
    token = wishes.register("save", [original], "Желаемое")
    key = key_of(original)
    wishes.import_selection("save", token, [key], 1)
    transport = SelectedTransport(tmp_path, {fixed["id"]: as_detail(fixed, state_id=2, active=False)})
    new, = await run(transport, [saved_offer(fixed, card=True)])
    assert new["status"] == "unavailable"
    assert new["observation"]["catalog_availability"]["state"] == "temporarily_unavailable"
    assert new["current"]["stock"] is None and new["current"]["availability"] == "unknown"
    assert wishes.update_check(key, new["current"], new["status"], new["checked_at"]) == "archived_unavailable"
