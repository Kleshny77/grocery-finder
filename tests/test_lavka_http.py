import json
import httpx
import pytest

from grocery.lavka import BASE
from grocery.lavka_http import LavkaHttp
from grocery.models import SearchRequest
from grocery.ranking import access_group


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["closed", "wrong_house", "demo", "wrong_depot", "wrong_position", "site_block"])
async def test_home_catalog_only_uses_its_returned_building_warehouse_and_regular_products(case):
    req = SearchRequest(query="кола")
    lon, lat = req.location.longitude, req.location.latitude
    location = [lon, lat]
    service = {"depotId": "A", "depotAddress": "Склад А", "currency": "RUB", "isOpen": False}
    state = {"currentAddress": {"city": "Москва", "street": "Амурская улица",
             "house": "1Ак4" if case == "wrong_house" else "1Ак3", "lat": lat, "lon": lon,
             "isExact": True, "isDemoLavka": case == "demo"}, "depotLocation": {"locationArr": location},
             "serviceInfo": {"regular": service}}
    queries = {"queries": [{"queryKey": ["CommonServiceInfo", "regular", lon, 1 if case == "wrong_position" else lat],
               "state": {"data": {**service, "depotId": "B" if case == "wrong_depot" else "A"}}}]}
    props = {"authProxyCsrfToken": "private-value", "csrfToken": "private-value"}
    page = "".join(f'<script id="{k}">{json.dumps(v)}</script>' for k, v in
                   [("storedehydratedstate-data", state), ("__react_query_state__-data", queries), ("__page_props__-data", props)])
    product = {"id": "a", "title": "Cola", "longTitle": "Cola без сахара", "amount": "1,5 л", "currentPrice": 115}
    def respond(request):
        if request.method == "GET":
            return httpx.Response(403 if case == "site_block" else 200, text=page)
        assert case == "closed" and json.loads(request.content)["position"]["location"] == location
        if request.url.path.endswith("/product"):
            return httpx.Response(200, json={"product": {**product, "options": {"ingredients": {"pfcTraits":
                [{"id": "calories", "unit": "ккал", "measures": {"per100ml": "0.3"}}]}}}})
        return httpx.Response(200, json={"cacheProducts": [product, {**product, "id": "b"}],
            "layoutItems": [{"type": "good", "id": "a", "depotType": "regular"},
                            {"type": "good", "id": "b", "depotType": "supermarket"}]})
    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(respond)) as client:
        if case in ("wrong_position", "wrong_depot"):
            with pytest.raises(ValueError):
                await LavkaHttp(None).read(client, req)
            return
        result = await LavkaHttp(None).read(client, req)
    assert "private-value" not in result.model_dump_json()
    if case != "closed":
        assert not result.offers
        assert result.status == ("network_blocked" if case == "site_block" else "unsupported_region")
        return
    offer, = result.offers
    assert offer.name == "Cola без сахара" and offer.unit_price == 76.67 and offer.nutrition.basis == "100ml"
    assert access_group(offer, req) == "address_catalog" and not offer.delivery_address_verified
