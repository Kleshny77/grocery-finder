from copy import deepcopy
from datetime import datetime

import httpx
import pytest

from grocery.models import SearchRequest
from tests.retail_requests import retail_search_request
from grocery.offer_state import availability_observation
from grocery.ranking import rank
from grocery.transport import NetworkBlocked
from grocery.x5 import ChizhikScoped, PerekrestokAccess, PyaterochkaScoped, X5_IMPLEMENTATION, ordinary_price, native_nutrition, quantity_promotion


def test_native_unconditional_sale_preserves_reference_and_ignores_cpd():
    from grocery.x5 import single_item_sale
    assert single_item_sale({'regular':'109.99','discount':'65.99','cpd_promo_price':'30'}) == (65.99,109.99)
    assert ordinary_price({'regular':'99.99','discount':None,'cpd_promo_price':'50'}) == 99.99
    detail=[{'value':'65.99','placement_type':'promotional_primary'},
            {'value':'109.99','placement_type':'regular_secondary'}]
    assert ordinary_price(detail)==65.99 and single_item_sale(detail)==(65.99,109.99)
    assert single_item_sale([*detail,detail[0]]) is None


@pytest.mark.asyncio
async def test_detail_sale_replaces_search_price_and_reports_discount():
    class Sale(NativeX5):
        async def json(self,url,**kwargs):
            data=await super().json(url,**kwargs)
            if '/products/' in url:
                data['prices']=[{'value':'60','placement_type':'promotional_primary'},
                                {'value':'90','placement_type':'regular_secondary'}]
            return data
    req=SearchRequest(query='творог')
    result=await PyaterochkaScoped(Sale()).search(req)
    assert all(o.price_rub==60 and o.regular_price_rub==90 for o in result.offers)
    assert rank(result.offers,req)['discount_offers'][0]['discount_percent']==33.3


def test_nutrition_needs_current_renderer_basis_and_preserves_unknown_fiber():
    data = {'nutrients':[{'text':'белки','value':'16.0'},{'text':'ккал','value':'94.0'}]}
    assert native_nutrition(data).basis == 'unknown'
    data['_published_label_basis'] = {'basis':'100g','evidence_url':'https://5ka-cdn.x5static.net/current-product.js'}
    nutrition = native_nutrition(data)
    assert nutrition.basis == '100g' and nutrition.protein == 16 and nutrition.kcal == 94
    assert nutrition.fiber is None


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("renderer_verified", [False, True])
async def test_worker_applies_renderer_basis_to_the_actual_product(wrapped, renderer_verified):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from grocery.background_x5 import BackgroundX5
    from grocery.live_product import x5_product_content

    product = json.loads((Path(__file__).parent / "fixtures/x5_selected_detail.json").read_text())
    basis = product.pop("_published_label_basis")
    if not renderer_verified:
        # A field in the seller JSON cannot replace the worker's renderer check.
        product["_published_label_basis"] = basis
    data = {"data": product} if wrapped else product
    reply = {"status": 200, "data": data}
    if renderer_verified:
        reply["published_label_basis"] = basis
    reader = BackgroundX5(SimpleNamespace())
    reader.process = SimpleNamespace(stdin=SimpleNamespace(write=Mock(), drain=AsyncMock()))
    reader.receive = AsyncMock(return_value=reply)

    detail = await reader.get(f"{reader.catalog_base}/catalog/v2/stores/37PB/products/3634908", mode="store")
    label = x5_product_content(detail, "3634908")["nutrition"]
    assert (label["basis"], label["protein"], label["kcal"]) == (
        ("100g", 16.0, 157.0) if renderer_verified else ("unknown", None, None)
    )


@pytest.mark.parametrize('signature',['от 2 шт','от 3 шт.'])
def test_native_multibuy_price_preserves_the_single_item_price(signature):
    prices=[{'value':'116.99','price_signature':signature,'placement_type':'promotional_primary'},
            {'value':'129.99','placement_type':'regular_secondary'}]
    assert ordinary_price(prices)==129.99
    assert quantity_promotion(prices).price_rub==116.99
    assert quantity_promotion(prices).minimum_quantity==int(signature[3])


@pytest.mark.parametrize('signature',['от 1000 ₽ в корзине','по карте','персональная цена','от 2 шт по карте','от 0 шт'])
def test_unknown_promotion_conditions_are_not_interpreted_as_multibuy(signature):
    prices=[{'value':'70','price_signature':signature,'placement_type':'promotional_primary'},
            {'value':'100','placement_type':'regular_secondary'}]
    assert quantity_promotion(prices) is None and ordinary_price(prices) is None


@pytest.mark.asyncio
async def test_multibuy_metadata_survives_the_store_scoped_reader():
    class MultiBuy(NativeX5):
        async def json(self,url,**kwargs):
            data=await super().json(url,**kwargs)
            if '/products/' in url:
                data['prices']=[{'value':'65','price_signature':'от 2 шт','placement_type':'promotional_primary'},
                                {'value':'90','placement_type':'regular_secondary'}]
            return data
    result=await PyaterochkaScoped(MultiBuy()).search(SearchRequest(query='творог'))
    assert all(o.price_rub==90 and o.quantity_promotion.price_rub==65 for o in result.offers)


@pytest.mark.asyncio
async def test_native_price_list_does_not_drop_detail_card():
    class ListPriceTransport(NativeX5):
        async def json(self, url, **kwargs):
            data = await super().json(url, **kwargs)
            if '/products/' in url:
                data['prices'] = [{'placement_type': 'regular_primary', 'value': '79.99'},
                                  {'placement_type': 'loyalty_primary', 'value': '59.99'}]
                data['nutritionalValue'] = 'На 100 г: белки 17 г; 120 ккал'
            return data
    result = await PyaterochkaScoped(ListPriceTransport()).search(SearchRequest(query='творог'))
    assert len(result.offers) == 3
    assert all(o.price_rub == 79.99 and o.nutrition.protein == 17 for o in result.offers)
    assert ordinary_price([{'placement_type': 'loyalty_primary', 'value': '59.99'}]) is None


class NativeX5:
    pages = {}

    def __init__(self):
        self.calls = []
        self.blocked = False
        self.map_generic_id_only = False
        self.search_store_override = None
        self.detail_store_override = None
        self.stock = None
        self.available = True
        self.detail_price = 80

    async def json(self, url, **kwargs):
        self.calls.append((url, deepcopy(kwargs)))
        if self.blocked:
            raise NetworkBlocked("Cookie: private-value; upstream report contains private data")
        if url.endswith("/shop/points"):
            return {"items": []}
        if url.endswith("/stores/map") or url.endswith("/shops"):
            point = SearchRequest(query="творог").location
            return {"items": [{("id" if self.map_generic_id_only else "store_id"): str(index),
                               "address": f"Москва, Амурская, {index}",
                               "location": {"latitude": point.latitude + index * .0001, "longitude": point.longitude}}
                              for index in range(1, 4)]}
        store_id = url.split("/stores/", 1)[1].split("/", 1)[0]
        if url.endswith("/search"):
            value = {"plu": "123", "name": "Творог 200 г", "prices": {"regular": 90, "discount": 60},
                     "is_available": self.available, "stock": self.stock,
                     "stock_limit": 99, "store_id": self.search_store_override or store_id}
            return {"products": [value]}
        assert url.endswith("/products/123")
        return {"plu": "123", "prices": {"regular": self.detail_price},
                "is_available": self.available, "stock": self.stock,
                "store_id": self.detail_store_override or store_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status,code", [(401, "needs_login"), (403, "http_forbidden"), (429, "rate_limited")])
async def test_pyaterochka_stops_details_on_access_refusal(http_status, code):
    class RefusedDetail(NativeX5):
        async def json(self, url, **kwargs):
            payload = await super().json(url, **kwargs)
            if "/stores/2/products/" in url:
                response = httpx.Response(http_status, request=httpx.Request("GET", url))
                response.raise_for_status()
            return payload

    transport = RefusedDetail()
    result = await PyaterochkaScoped(transport).search(SearchRequest(query="творог"))
    assert [offer.price_rub for offer in result.offers] == [80, 60, 60]
    assert result.status == "partial" and result.truncated and result.error_code == code
    expected = {"stage": "detail", "code": code, "http_status": http_status}
    assert result.browser_evidence["failure_scope"] == "source"
    assert result.browser_evidence["read_failure"] == expected
    assert all(row["read_failure"] == expected and row["stop_reason"] == code
               for row in result.browser_evidence["pagination"])
    assert [url.split("/stores/")[-1] for url, _ in transport.calls if "/products/" in url] == [
        "1/products/123", "2/products/123"]
    assert all(len(offer.evidence_urls) == 1 for offer in result.offers[1:])


@pytest.mark.asyncio
async def test_pyaterochka_missing_detail_keeps_listing_and_does_not_stop_catalog():
    class MissingDetail(NativeX5):
        async def json(self, url, **kwargs):
            payload = await super().json(url, **kwargs)
            if "/stores/2/products/" in url:
                response = httpx.Response(404, request=httpx.Request("GET", url))
                response.raise_for_status()
            return payload

    transport = MissingDetail()
    result = await PyaterochkaScoped(transport).search(SearchRequest(query="творог"))
    assert [offer.price_rub for offer in result.offers] == [80, 60, 80]
    assert result.error_code is None and "read_failure" not in result.browser_evidence
    assert len(result.offers[1].evidence_urls) == 1
    assert result.offers[1].availability == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("detail_kind", ["matching", "matching_compact", "other_variant", "other_store"])
async def test_pyaterochka_search_keeps_label_provenance_only_for_its_verified_variant(detail_kind):
    from grocery.catalog_labels import verified_label_origin

    class LabelTransport(NativeX5):
        async def json(self, url, **kwargs):
            data = await super().json(url, **kwargs)
            if url.endswith("/search"):
                data["products"][0]["image_links"] = {
                    "normal": ["https://catalog-images.x5static.net/listing.jpg"]
                }
                return data
            if "/products/" not in url:
                return data
            data["name"] = "Творог 200 г" if detail_kind != "other_variant" else "Творог с изюмом 200 г"
            if detail_kind == "matching_compact":
                data["name"] = "Творог 200г"
            data["image_links"] = {"normal": ["https://catalog-images.x5static.net/detail.jpg"]}
            data["nutrients"] = [{"text": "белки", "value": "16"}]
            data["_published_label_basis"] = {
                "basis": "100g", "evidence_url": "https://5ka-cdn.x5static.net/_next/static/chunks/pages/product/current.js"
            }
            data.pop("prices")
            if detail_kind == "other_variant":
                data.update(prices={"regular": 44}, stock=0, is_available=False, composition="Изюм")
            return {"data": data, "meta": {"store_id": "wrong" if detail_kind == "other_store" else data["store_id"]}}

    result = await PyaterochkaScoped(LabelTransport()).search(SearchRequest(query="творог"))
    assert len(result.offers) == 3
    for offer in result.offers:
        origin = verified_label_origin(offer)
        if detail_kind in ("matching", "matching_compact"):
            assert offer.nutrition.protein == 16 and offer.price_rub == 60
            assert origin["identity"]["store_id"] == offer.store.id
            assert origin["observed_at"] > offer.observed_at
            assert offer.metrics["product_photo"]["images"] == ["https://catalog-images.x5static.net/detail.jpg"]
        else:
            assert origin is None
        if detail_kind == "other_store":
            assert not offer.store_context_verified and offer.nutrition.basis == "unknown"
        if detail_kind == "other_variant":
            assert offer.store_context_verified and offer.price_rub == 60
            assert offer.stock is None and offer.availability == "confirmed"
            assert offer.nutrition.basis == "unknown" and offer.ingredients is None
            assert offer.metrics["product_photo"]["images"] == ["https://catalog-images.x5static.net/listing.jpg"]
            assert offer.live_catalog_url is None
            assert len(offer.evidence_urls) == 1 and "/search?" in offer.evidence_urls[0]


@pytest.mark.asyncio
async def test_pyaterochka_uses_native_http_transport_for_map_search_and_details():
    class NativeTransport(NativeX5):
        async def x5_json(self, url, *, params):
            return await super().json(url, params=params)

        async def json(self, *args, **kwargs):
            pytest.fail("The legacy HTTP method must not shadow the native transport")

    transport = NativeTransport()
    result = await PyaterochkaScoped(transport).search(SearchRequest(query="творог"))
    assert len(result.offers) == 3
    assert {offer.catalog_product_id for offer in result.offers} == {'123'}
    assert any(url.endswith('/stores/map') for url, _ in transport.calls)
    assert any(url.endswith('/search') for url, _ in transport.calls)
    assert any('/products/' in url for url, _ in transport.calls)


@pytest.mark.asyncio
async def test_pyaterochka_uses_package_weight_from_matching_detail():
    class NativeTransport(NativeX5):
        async def x5_json(self, url, *, params):
            data = await self.json(url, params=params)
            if url.endswith('/search'):
                data['products'][0]['name'] = 'Творог обезжиренный БЗМЖ'
            elif url.endswith('/products/123'):
                data['package_quantity'] = '180 г'
            return data

    result = await PyaterochkaScoped(NativeTransport()).search(SearchRequest(query='творог'))
    assert len(result.offers) == 3
    assert all((o.amount, o.amount_unit) == (180, 'g') for o in result.offers)


@pytest.mark.asyncio
@pytest.mark.parametrize('moved', [False, True])
async def test_selected_tagilskaya_branch_uses_official_sap_and_checks_coordinates(moved):
    class NativeTransport(NativeX5):
        async def x5_json(self, url, *, params):
            if url.endswith('/cita/v1/stores/3B98'):
                return {'sap_code':'3B98', 'address':'г Москва, ул Тагильская, д 3 к 4',
                        'lat':55.808 if moved else 55.81617345, 'lon':37.75896617}
            assert '/stores/3B98/' in url
            return await super().json(url, params=params)

    result = await PyaterochkaScoped(NativeTransport()).search(
        retail_search_request(query='творог', pyaterochka_store='3B98'))
    assert bool(result.offers) is (not moved)
    if result.offers:
        assert result.offers[0].store.id == '3B98'
        assert result.offers[0].store_context_verified


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [PyaterochkaScoped, ChizhikScoped, PerekrestokAccess])
async def test_x5_block_is_reported_without_sample_offers_or_private_exception(provider):
    transport = NativeX5()
    transport.blocked = True
    result = await provider(transport).search(SearchRequest(query="творог"))
    assert result.status == "network_blocked"
    assert not result.offers
    assert "private-value" not in result.message
    assert "до входа" in result.message


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [PyaterochkaScoped, ChizhikScoped])
async def test_scoped_x5_checks_all_nearby_real_catalog_ids(provider):
    transport = NativeX5()
    result = await provider(transport).search(SearchRequest(query="творог"))
    calls = [(url, kwargs) for url, kwargs in transport.calls if url.endswith("/search")]
    assert {url.split("/stores/")[1].split("/")[0] for url, _ in calls} == {"1", "2", "3"}
    assert all(kwargs["params"]["mode"] == "store" and kwargs["params"]["q"] == "творог" for _, kwargs in calls)
    assert len(result.offers) == 3
    assert all(offer.store_context_verified for offer in result.offers)
    assert all(offer.price_rub == 80 for offer in result.offers)
    # An order ceiling is not an inventory count; availability is explicit here.
    assert all(offer.stock is None and offer.availability == "confirmed" for offer in result.offers)
    assert rank(result.offers, SearchRequest(query="творог"))["winners"]["price"]["kg"].price_rub == 80


@pytest.mark.asyncio
async def test_chizhik_map_record_id_is_not_guessed_to_be_catalog_id():
    transport = NativeX5()
    transport.map_generic_id_only = True
    result = await ChizhikScoped(transport).search(SearchRequest(query="творог"))
    assert not result.offers
    assert result.status == "partial"
    assert len(transport.calls) == 1
    assert "не сопоставлены" in result.message


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["search_store_override", "detail_store_override"])
async def test_x5_conflicting_reply_cannot_win(field):
    transport = NativeX5()
    setattr(transport, field, "different")
    result = await PyaterochkaScoped(transport).search(SearchRequest(query="творог"))
    assert all(not offer.store_context_verified for offer in result.offers)
    assert rank(result.offers, SearchRequest(query="творог"))["winners"]["price"] == {}


@pytest.mark.asyncio
async def test_zero_stock_wins_over_positive_is_available_flag():
    transport = NativeX5()
    transport.stock = 0
    result = await PyaterochkaScoped(transport).search(SearchRequest(query="творог"))
    assert all(offer.availability == "unavailable" for offer in result.offers)
    assert rank(result.offers, SearchRequest(query="творог"))["winners"]["price"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("listing", "detail", "expected_stock", "expected_status", "stock_source"), [
    ({"is_available": True, "stock": 3}, {}, 3, "confirmed", "search"),
    ({"is_available": False}, {"stock": "4"}, 4, "confirmed", "detail"),
    ({"is_available": True, "stock": 3}, {"is_available": False}, None, "unavailable", "detail"),
    ({"is_available": True}, {"is_available": True, "stock": 0}, 0, "unavailable", "detail"),
    ({}, {"is_available": "true", "stock": "до 10", "stock_limit": 99}, None, "unknown", None),
])
async def test_pyaterochka_stock_tracks_the_response_that_observed_it(
    monkeypatch, listing, detail, expected_stock, expected_status, stock_source
):
    class StockTransport(NativeX5):
        async def json(self, url, **kwargs):
            payload = await super().json(url, **kwargs)
            if url.endswith("/search"):
                item, = payload["products"]
                for field in ("stock", "is_available"):
                    item.pop(field, None)
                item.update(listing, uom="шт")
            elif "/products/" in url:
                for field in ("stock", "is_available"):
                    payload.pop(field, None)
                payload.update(detail, name="Творог 200 г", uom="шт")
            return payload

    listed_at = "2026-12-01T10:00:00+00:00"
    detailed_at = "2026-12-01T10:00:40+00:00"
    check_at = datetime.fromisoformat("2026-12-01T10:05:20+00:00")
    response_times = iter([listed_at] * 3 + [detailed_at] * 3)
    monkeypatch.setattr("grocery.x5.now", lambda: next(response_times))
    result = await PyaterochkaScoped(StockTransport()).search(SearchRequest(query="творог"))
    assert len(result.offers) == 3
    for offer in result.offers:
        assert offer.store_context_verified and offer.price_rub == 80
        assert offer.observed_at == detailed_at
        assert (offer.stock, offer.availability) == (expected_stock, expected_status)
        assert offer.stock_observed_at == {"search": listed_at, "detail": detailed_at}.get(stock_source)
        assert offer.stock_evidence == (f"x5_store_{stock_source}" if stock_source else None)
        observed = availability_observation(offer.model_dump(), as_of=check_at)
        expected = {"confirmed": "available", "unavailable": "unavailable"}[expected_status] if stock_source == "detail" else "unknown"
        assert observed["state"] == expected


@pytest.mark.asyncio
async def test_perekrestok_access_probe_success_does_not_claim_catalog_coverage():
    result = await PerekrestokAccess(NativeX5()).search(SearchRequest(query="творог"))
    assert result.status == "partial"
    assert not result.offers
    assert X5_IMPLEMENTATION["perekrestok"]["kind"] == "access_guard_only"
    assert "товары в сравнение не добавляются" in result.message
    assert all(not value["live_catalog_verified"] for value in X5_IMPLEMENTATION.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("card_code,card_address,search_store,success", [
    ("37PB", "Москва, ул. Амурская, д. 1А, корп. 3", None, True),
    ("33BA", "Москва, ул. Амурская, д. 1А, корп. 1", None, False),
    ("37PB", "Москва, ул. Амурская, д. 1А, корп. 31", None, False),
    ("37PB", "Москва, ул. Амурская, д. 1А, корп. 3", "33BA", False),
])
async def test_exact_store_never_uses_delivery_or_other_corpus(card_code, card_address, search_store, success):
    from grocery.eda import MultiCatalog

    class StoreCard(NativeX5):
        async def json(self, url, **kwargs):
            if url.endswith("/cita/v1/stores/37PB"):
                return {"sapCode": card_code, "address": card_address, "lat": 55.80835, "lon": 37.76008}
            return await super().json(url, **kwargs)

    class NoDelivery:
        async def search(self, request):
            pytest.fail("An exact-store search must not query delivery")

    transport = StoreCard()
    transport.search_store_override = search_store
    req = retail_search_request(query="творог", pyaterochka_store="37PB", verified_only=False)
    result = await MultiCatalog("pyaterochka", PyaterochkaScoped(transport), NoDelivery()).search(req)
    assert bool(rank(result.offers, req)["winners"]["price"]) == success
