from copy import deepcopy

import httpx
import pytest

from grocery import globus_catalog as catalog
from grocery.budget import Budget, consume, current_budget
from grocery.providers import Globus


PATH = "/catalog/fixture-117/"
FIRST = "2026-12-03T01:18:01Z"
LATER = "2026-12-04T01:18:01Z"


def native_product(index):
    return {
        "id": str(10000 + index), "name_optional": "Творог", "name_required": "5%, 180 г",
        "main_category_id": 117, "price": 10990, "order_price": 10990, "cost": None,
        "price_representation": {"main_value": 10990, "additional_value": None,
                                 "comments": [], "chips_text": None},
        "package_type": "piece", "unit_basket_text": "шт", "unit_price_text": "1 шт",
        "basket_min_volume": 1, "basket_step": 1, "promotions": [],
        "preview_image": {"url": f"https://image.globus.ru/mobile/{10000 + index}.jpg"},
        "quantity": 50, "quantity_max": 99, "active": True,
    }


class CatalogTransport:
    """Only the published API response shape; every read consumes the real job budget."""

    def __init__(self, total=45, *, mutate=None, wrong_after=False, price=10990):
        self.total, self.mutate, self.wrong_after, self.price = total, mutate, wrong_after, price
        self.calls, self.app_ids, self.list_pages = [], set(), []
        self.selected = False

    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        consume()
        assert url.startswith(Globus.base)
        route = url.removeprefix(Globus.base)
        assert headers.get("X-App-Id") and not any(key.lower() == "authorization" for key in headers)
        self.app_ids.add(headers["X-App-Id"])
        self.calls.append((route, method, deepcopy(json)))
        if route == "directories/stores":
            assert method == "GET" and kwargs["follow_redirects"] is False
            return {"data": {"stores": [{"id": 5017, "name": "Глобус контрольный"}]}}
        if route == "context":
            if method == "PATCH":
                assert kwargs["follow_redirects"] is False
                assert json == {"context": {"purchase_method": 1, "store_id": 5017}}
                self.selected = True
                return {"data": {}}
            assert method == "GET"
            return {"data": {"context": {"user_uuid": None, "purchase_method": 1,
                "store_id": 5102 if self.wrong_after and self.list_pages else 5017,
                "im_available": False}}}
        assert route == "catalog:product-list" and method == "POST" and self.selected
        assert kwargs["follow_redirects"] is False
        page = json["pagination"]["page"]
        assert json == {"url": PATH, "category_id": 117, "sort": "default",
            "include": ["category", "products"], "is_tag": False, "is_edlp": False,
            "pagination": {"per_page": 40, "page": page}}
        self.list_pages.append(page)
        products = [native_product(index) for index in range((page - 1) * 40, min(page * 40, self.total))]
        for product in products:
            product.update(price=self.price, order_price=self.price)
            product["price_representation"]["main_value"] = self.price
        data = {"url": PATH, "category": {"id": 117, "name": "Контрольная категория"},
                "products": {"items": products, "pagination": {"page": page, "per_page": 40,
                    "total": self.total, "total_page": (self.total + 39) // 40}}}
        if self.mutate:
            self.mutate(page, data)
        return {"data": data}


class NavigationTransport(CatalogTransport):
    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        if not url.endswith("/header"):
            return await super().json(url, method=method, headers=headers, json=json, **kwargs)
        consume()
        assert self.selected and headers["X-App-Id"] in self.app_ids
        assert method == "POST" and json == {"include": ["dropdown", "menu"]}
        assert kwargs["follow_redirects"] is False
        self.calls.append(("header", method, deepcopy(json)))
        self.list_pages.append(1)  # Enable the context-change fixture after the header.
        root = {"id": 10121409, "name": "Собственное производство",
                "url": "/catalog/sobstvennoe-proizvodstvo-10121409/", "categories": [
                    {"id": 20121411, "name": "Кулинария",
                     "url": "/catalog/sobstvennoe-proizvodstvo-10121409/kulinariya-20121411"},
                    {"id": 2020121411, "name": "Кулинария",
                     "url": "/catalog/sobstvennoe-proizvodstvo-2010121409/kulinariya-2020121411/"}]}
        return {"data": {"menu": {"catalog": [root]}, "dropdown": {"hidden": "never saved"}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_after", [False, True])
async def test_navigation_uses_only_readback_verified_store_and_preserves_distinct_paths(wrong_after):
    transport = NavigationTransport(wrong_after=wrong_after)
    result = await catalog.inspect_navigation(transport, "5017")
    assert [route for route, *_ in transport.calls] == [
        "directories/stores", "context", "context", "context", "header", "context"]
    assert result["selected_context_verified"] is not wrong_after
    assert result["request_budget"] == {"used": 6, "limit": 6}
    assert not result["category_exhaustiveness_verified"] and not result["category_revision_verified"]
    if wrong_after:
        assert result["nodes"] == [] and result["status"] == "partial"
        assert result["error_code"] == "globus_context_unverified"
    else:
        assert result["status"] == "observed" and result["navigation_roots"] == 1
        assert result["navigation_rows"] == 3 and "never saved" not in str(result)
        first, second = result["nodes"][1:]
        assert first["name"] == second["name"] and first["url"] != second["url"]
        assert first["parent_ids"] == second["parent_ids"] == [10121409]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [45, 0])
async def test_exact_native_category_reads_40_plus_5_or_explicit_zero(total):
    transport = CatalogTransport(total)
    outer = Budget(99)
    token = current_budget.set(outer)
    try:
        result = await catalog.inspect_category(transport, "5017", PATH)
        assert current_budget.get() is outer and outer.used == 0
    finally:
        current_budget.reset(token)
    assert result["status"] == "observed" and result["selected_context_verified"]
    assert result["published_category_read_complete"] and not result["physical_shelf_verified"]
    assert result["store_id"] == "5017" and result["scope"] == "selected_store_category"
    assert transport.list_pages == ([1, 2] if total else [1]) and len(transport.app_ids) == 1
    assert result["request_budget"] == {"used": 7 if total else 6, "limit": 8}
    assert [len(page["products"]) for page in result["pages"]] == ([40, 5] if total else [0])
    fields = result["catalog_field_coverage"]
    assert fields["assortment"] == {"confirmed": total, "total": total, "total_basis": "source_reported"}
    assert fields["price"] == fields["exact_name"] == {"confirmed": total, "total": total}
    for field in ("availability", "working_photo", "nutrition", "complete_card"):
        assert fields[field]["confirmed"] == 0
    assert result["photo_url_candidates"] == total and result["display_prices_observed"] == total


@pytest.mark.asyncio
async def test_assorted_listing_counts_towards_published_rows_without_exact_title_or_photo():
    def assortment(_page, data):
        data["products"]["items"][0]["name_optional"] = "Чай в ассортименте,"

    result = await catalog.inspect_category(CatalogTransport(2, mutate=assortment), "5017", PATH)
    fields = result["catalog_field_coverage"]
    assert result["published_category_read_complete"]
    assert fields["assortment"]["confirmed"] == fields["price"]["confirmed"] == 2
    assert fields["exact_name"] == {"confirmed": 1, "total": 2}
    assert result["photo_url_candidates"] == 1
    assert result["unresolved_variant_skus"] == ["10000"]


@pytest.mark.asyncio
async def test_catalogue_status_outlives_price_rejection_and_excludes_unresolved_variants():
    def set_states(_page, data):
        products = data["products"]["items"]
        products[0].update(state_id=1, active=True, price=0, quantity=0, quantity_max=99)
        products[1].update(state_id=2, active=False)
        products[2].update(state_id=4, active=True)
        products[3].update(state_id=1, name_optional="Чай в ассортименте")

    report = await catalog.inspect_category(CatalogTransport(4, mutate=set_states), "5017", PATH)
    page, = report["pages"]
    first, second, conflict, assorted = page["products"]
    proof = first["catalog_availability"]
    assert proof["state"] == "available" and proof["observed_at"] == page["observed_at"]
    assert proof["store_id"] == "5017" and proof["sku"] == first["sku"]
    assert proof["physical_stock_verified"] is False and "ordinary_price_rub" not in first
    assert second["catalog_availability"]["state"] == "temporarily_unavailable"
    assert "catalog_availability" not in conflict and assorted["catalog_availability"]["state"] == "available"
    assert report["catalog_availability_counts"] == {"available": 2, "temporarily_unavailable": 1, "unknown": 1}
    assert report["catalog_field_coverage"]["availability"] == {"confirmed": 2, "total": 4}
    assert report["physical_shelf_verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("total,url,category_id,accepted", [
    (0, "", 117, True),
    (0, "/catalog/foreign-117/", 117, False),
    (1, "", 117, False),
    (0, "", 118, False),
])
async def test_empty_native_url_requires_exact_category_and_explicit_zero(total, url, category_id, accepted):
    def native_shape(page, data):
        data["url"] = url
        data["category"]["id"] = category_id

    transport = CatalogTransport(total, mutate=native_shape)
    result = await catalog.inspect_category(transport, "5017", PATH)
    assert transport.list_pages == [1]
    if accepted:
        assert result["status"] == "observed" and result["selected_context_verified"]
        assert result["published_category_read_complete"] and result["pages"][0]["products"] == []
        assert result["pages"][0]["pagination"] == {"page": 1, "per_page": 40, "total": 0, "total_page": 0}
        assert not result["physical_shelf_verified"]
        offline = CatalogTransport()
        resumed = await catalog.inspect_category(offline, "5017", PATH, previous=result)
        assert resumed["pages"] == result["pages"] and resumed["request_budget"]["used"] == 0
        assert not offline.calls
    else:
        assert result["error_code"] == "globus_category_response_unverified"
        assert result["pages"] == [] and not result["published_category_read_complete"]


@pytest.mark.asyncio
async def test_resume_rechecks_boundary_preserves_old_prices_and_finishes_without_network(monkeypatch):
    monkeypatch.setattr(catalog, "now", lambda: FIRST)
    initial_transport = CatalogTransport()
    first = await catalog.inspect_category(initial_transport, "5017", PATH, max_requests=6)
    original = deepcopy(first)
    assert first["request_budget"] == {"used": 6, "limit": 6}
    assert len(first["pages"]) == 1 and not first["published_category_read_complete"]
    idle = CatalogTransport()
    too_small = await catalog.inspect_category(idle, "5017", PATH, previous=first, max_requests=6)
    assert too_small["error_code"] == "request_budget" and too_small["request_budget"]["used"] == 0
    assert not idle.calls and too_small["pages"] == first["pages"]
    monkeypatch.setattr(catalog, "now", lambda: LATER)
    reopened = CatalogTransport(price=11990)
    done = await catalog.inspect_category(reopened, "5017", PATH, previous=first, max_requests=7)
    assert done["published_category_read_complete"] and done["request_budget"] == {"used": 7, "limit": 7}
    assert reopened.list_pages == [1, 2] and len(reopened.app_ids) == 1
    assert reopened.app_ids.isdisjoint(initial_transport.app_ids)
    assert done["pages"][0] == first["pages"][0] and first == original
    assert done["pages"][0]["observed_at"] == FIRST and done["pages"][1]["observed_at"] == LATER
    assert done["pages"][0]["products"][0]["ordinary_price_rub"] == 109.90
    assert done["pages"][1]["products"][0]["ordinary_price_rub"] == 119.90
    offline = CatalogTransport()
    replay = await catalog.inspect_category(offline, "5017", PATH, previous=done)
    assert replay["pages"] == done["pages"] and replay["request_budget"]["used"] == 0 and not offline.calls
    assert current_budget.get() is None


@pytest.mark.asyncio
async def test_wrong_store_after_read_discards_unconfirmed_pages():
    transport = CatalogTransport(wrong_after=True)
    result = await catalog.inspect_category(transport, "5017", PATH)
    assert result["status"] == "partial" and result["error_code"] == "globus_context_unverified"
    assert result["pages"] == [] and not result["selected_context_verified"]
    assert not result["published_category_read_complete"] and result["catalog_field_coverage"]["price"]["confirmed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["category_id", "category_url", "shape", "page", "total", "duplicate", "overlap"])
async def test_native_mismatch_or_overlap_cannot_commit_a_category(case):
    def corrupt(page, data):
        if case == "category_id":
            data["category"]["id"] = 118
        elif case == "category_url":
            data["url"] = "/catalog/foreign-117/"
        elif case == "shape":
            data["products"] = data["products"]["items"]
        elif case == "page":
            data["products"]["pagination"]["page"] = page + 1
        elif case == "total" and page == 2:
            data["products"]["pagination"]["total"] = 44
            data["products"]["items"].pop()
        elif case == "duplicate":
            data["products"]["items"][1]["id"] = data["products"]["items"][0]["id"]
        elif case == "overlap" and page == 2:
            data["products"]["items"][0]["id"] = "10000"

    result = await catalog.inspect_category(CatalogTransport(mutate=corrupt), "5017", PATH)
    assert result["status"] == "partial" and result["error_code"].startswith("globus_category_")
    assert result["pages"] == [] and not result["published_category_read_complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["order", "total", "wrong_after"])
async def test_changed_resume_boundary_or_store_keeps_only_the_previous_confirmed_prefix(case):
    first = await catalog.inspect_category(CatalogTransport(), "5017", PATH, max_requests=6)
    original = deepcopy(first)

    def changed(page, data):
        assert page == 1
        if case == "order":
            data["products"]["items"].reverse()
        elif case == "total":
            data["products"]["pagination"]["total"] = 46

    transport = CatalogTransport(mutate=changed if case != "wrong_after" else None, wrong_after=case == "wrong_after")
    result = await catalog.inspect_category(transport, "5017", PATH, previous=first, max_requests=7)
    assert result["status"] == "partial" and result["pages"] == original["pages"] and first == original
    assert not result["published_category_read_complete"]
    assert result["catalog_field_coverage"]["assortment"]["confirmed"] == 40
    if case != "wrong_after":
        assert result["error_code"] == "globus_category_boundary_changed" and transport.list_pages == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["store", "request", "source", "duplicate", "page"])
async def test_invalid_saved_scope_is_rejected_before_any_request(case):
    first = await catalog.inspect_category(CatalogTransport(), "5017", PATH, max_requests=6)
    previous = deepcopy(first)
    if case == "store":
        previous["store_id"] = "5102"
    elif case == "request":
        previous["request"]["category_id"] = 118
    elif case == "source":
        previous["source"] = "other"
    elif case == "duplicate":
        previous["pages"][0]["products"][1]["sku"] = previous["pages"][0]["products"][0]["sku"]
    elif case == "page":
        previous["pages"][0]["pagination"]["page"] = 2
    transport = CatalogTransport()
    with pytest.raises(ValueError, match="globus_category_"):
        await catalog.inspect_category(transport, "5017", PATH, previous=previous)
    assert not transport.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429])
async def test_resume_source_denial_stops_without_retry_or_replacing_confirmed_prefix(status):
    first = await catalog.inspect_category(CatalogTransport(), "5017", PATH, max_requests=6)
    original = deepcopy(first)

    def deny(page, data):
        request = httpx.Request("POST", Globus.base + catalog.CATEGORY_ROUTE)
        response = httpx.Response(status, request=request, headers={"Retry-After": "120"})
        raise httpx.HTTPStatusError("fixture denial", request=request, response=response)

    transport = CatalogTransport(mutate=deny)
    result = await catalog.inspect_category(transport, "5017", PATH, previous=first, max_requests=7)
    assert result["error_code"] == "globus_source_unavailable" and result["http_status"] == status
    assert result["pages"] == original["pages"] and first == original
    assert result["request_budget"]["used"] == 5 and transport.list_pages == [1]
    assert not result["published_category_read_complete"] and current_budget.get() is None


@pytest.mark.parametrize("condition", ["promotion", "additional_value", "comments", "chips_text", "cost"])
def test_displaying_a_price_with_conditions_does_not_confirm_ordinary_price(condition):
    row = native_product(0)
    baseline = catalog.inspect_product(row)
    assert baseline["ordinary_price_rub"] == baseline["display_price_rub"] == 109.90
    if condition == "promotion":
        row["promotions"] = [{"title": "По карте"}]
    elif condition == "cost":
        row["cost"] = 9990
    else:
        row["price_representation"][condition] = ["По карте"] if condition == "comments" else "По карте"
    observed = catalog.inspect_product(row)
    assert observed["display_price_rub"] == 109.90 and observed["price_conditions_unverified"]
    assert "ordinary_price_rub" not in observed
    assert observed["sku"] == "10000" and observed["seller_variant"] == "5%, 180 г"


def test_explicit_secondary_price_without_card_is_separate_from_displayed_loyalty_price():
    row = native_product(0)
    row.update(cost=12990, promotions=[{"title": "С картой"}])
    row["price_representation"].update(style="special", additional_value=12990, comments=["без карты"])
    product = catalog.inspect_product(row)
    assert product["ordinary_price_rub"] == 129.90 and product["display_price_rub"] == 109.90
    assert product["display_price_requires_loyalty"] is True and "price_conditions_unverified" not in product


@pytest.mark.parametrize("change", [
    {"style": "default"}, {"comments": ["по карте"]}, {"additional_value": 11990},
    {"additional_value": 10990}, {"chips_text": "2+1"},
])
def test_secondary_value_without_exact_no_card_contract_is_not_an_ordinary_price(change):
    row = native_product(0)
    row.update(cost=12990, promotions=[{"title": "С картой"}])
    row["price_representation"].update(style="special", additional_value=12990, comments=["без карты"])
    row["price_representation"].update(change)
    product = catalog.inspect_product(row)
    assert product["display_price_rub"] == 109.90 and product["price_conditions_unverified"]
    assert "ordinary_price_rub" not in product and "display_price_requires_loyalty" not in product


@pytest.mark.parametrize("change", [
    {"price": 0}, {"price": 109.90}, {"order_price": 11990}, {"basket_step": 2},
    {"unit_price_text": "100 г"}, {"package_type": "weight"},
])
def test_unconfirmed_price_unit_or_package_retains_product_identity_without_numeric_price(change):
    product = catalog.inspect_product(native_product(0) | change)
    assert product["sku"] == "10000" and product["name"] == "Творог 5%, 180 г"
    assert "display_price_rub" not in product and "ordinary_price_rub" not in product
    assert not {"quantity", "stock", "availability", "nutrition"}.intersection(product)
