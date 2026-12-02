import copy
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from grocery.lavka import DETAIL_URL, FETCH_JSON, READ_CONTEXT, SEARCH_URL, WAIT_NATIVE_INIT, Lavka, product_nutrition, regular_product_ids, verify_context
from grocery.models import SearchRequest
from grocery.ranking import access_group, metrics
from grocery.transport import NeedsLogin


def context():
    return {
        "address": {"city": "Москва", "street": "Амурская улица", "house": "1Ак3", "lat": 55.80861,
                    "lon": 37.76061, "isExact": True, "flat": "PRIVATE-FLAT", "comment": "PRIVATE-COMMENT"},
        "location": [37.76061, 55.80861], "depotType": "regular",
        "service": {"depotId": "2023102403", "depotAddress": "Москва, Щелковское шоссе, 21А",
                    "status": "open", "isOpen": True, "currency": "RUB", "deliveryTimeText": "5–10 мин",
                    "defaultDeliveryMethod": "onDemand",
                    "pricingConditions": {"deliveryCost": 94, "minimalCartPrice": 0},
                    "freeDeliveryFrom": 2150},
        "authProxyCsrfToken": "PRIVATE-PROXY-TOKEN", "csrfToken": "PRIVATE-BFF-TOKEN",
    }


@pytest.mark.parametrize("keyed_service", [True, False])
def test_native_missing_storage_mode_uses_official_regular_default(keyed_service):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is only needed to exercise the pure page-extraction JavaScript")
    expected = context()
    state = {"currentAddress": expected["address"], "depotLocation": {"locationArr": expected["location"]},
             "storage": {}, "serviceInfo": {"regular": expected["service"]} if keyed_service else {}}
    scripts = {"storedehydratedstate-data": state,
               "__page_props__-data": {"pageData": {"serviceInfo": {**expected["service"], "depotId": "WRONG-UNBOUND-DEPOT"}}}}
    harness = """const fs=require('node:fs'); const scripts=JSON.parse(fs.readFileSync(0,'utf8'));
    globalThis.document={getElementById:id=>scripts[id]?{textContent:JSON.stringify(scripts[id])}:null};
    globalThis.window={__PAGE_PROPS__:scripts['__page_props__-data']};
    const result=(""" + READ_CONTEXT + ")();process.stdout.write(JSON.stringify(result));"
    result = subprocess.run([node, "-e", harness], input=json.dumps(scripts), text=True, capture_output=True, check=True)
    extracted = json.loads(result.stdout)
    assert extracted["depotType"] == "regular"
    selected, error = verify_context(extracted, SearchRequest(query="творог"))
    if keyed_service:
        assert error is None and selected == "Москва, Амурская улица, 1Ак3"
        assert extracted["service"]["depotId"] == "2023102403"
    else:
        assert selected is None and error and "depotId" not in extracted["service"]
    assert "PRIVATE" not in result.stdout  # Address extraction strips flat/comment.


def product(id="p", **values):
    return {"id": id, "title": "Тво\u00adрог 5%", "amount": "200 г", "currentPrice": 90,
            "available": True, "quantityLimit": "99", "remainingCount": None,
            "deepLink": "tvorog-5-200-gram", **values}


def layout(id="p", **values):
    return {"id": id, "type": "good", "depotType": "regular", "isSupermarket": False, **values}


def traits(measure="per100g", **values):
    return {"options": {"ingredients": {"pfcTraits": [
        {"id": key, "measures": {measure: str(value)}} for key, value in values.items()
    ]}}}


class FakeLocator:
    async def wait_for(self, **kwargs):
        assert kwargs == {"state": "attached", "timeout": 10000}


class FakePage:
    def __init__(self, selected=None, products=None, items=None, details=None):
        self.selected = context() if selected is None else selected
        self.products = [product()] if products is None else products
        self.items = [layout(p["id"]) for p in self.products] if items is None else items
        self.details = details or {}
        self.requests = []
        self.reloads = 0
        self.initialization_waits = 0

    async def reload(self, **kwargs):
        self.reloads += 1

    def locator(self, selector):
        assert selector == "#storedehydratedstate-data"
        return FakeLocator()

    async def wait_for_function(self, script, **kwargs):
        assert script == WAIT_NATIVE_INIT and kwargs == {"timeout": 10000}
        self.initialization_waits += 1

    async def evaluate(self, script, arg=None):
        if script == READ_CONTEXT:
            return copy.deepcopy(self.selected)
        assert script == FETCH_JSON
        self.requests.append(copy.deepcopy(arg))
        if arg["url"] == SEARCH_URL:
            return {"status": 200, "data": {"cacheProducts": self.products, "layoutItems": self.items,
                                           "csrfToken": "PRIVATE-RESPONSE-TOKEN"}}
        assert arg["url"] == DETAIL_URL
        id = arg["body"]["productId"]
        detail = self.details.get(id, product(id))
        return {"status": 200, "data": {"product": detail}}


class FakeTransport:
    def __init__(self, page):
        self.pages = {"lavka": page}
        self.runtime = Path("/unused-lavka-test-runtime")
        self.locks = {}

    async def page(self, source):
        return self.pages[source]


@pytest.mark.asyncio
async def test_exact_committed_address_is_used_and_secrets_never_return():
    page = FakePage(details={"p": product(currentPrice=100, **traits(calories=90, protein=16, fat=5, carbohydrate=3))})
    result = await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    assert page.reloads == 1
    assert page.initialization_waits == 1
    search = page.requests[0]
    assert search["body"]["position"] == {"location": [37.76061, 55.80861]}
    assert not search["body"]["useRetail"]
    assert search["body"]["additionalData"] == {"city": "Москва", "street": "Амурская улица", "house": "1Ак3"}
    assert "headers" not in search
    dumped = result.model_dump_json()
    assert "PRIVATE" not in dumped and "csrfToken" not in dumped
    assert all("PRIVATE" not in str(request) for request in page.requests)
    offer = result.offers[0]
    assert offer.name == "Творог 5%" and offer.price_rub == 100 and offer.unit_price == 500
    assert offer.store.id == "2023102403" and offer.store_context_verified
    assert offer.delivery_verified_address == "Москва, Амурская улица, 1Ак3"
    assert access_group(offer, SearchRequest(query="творог")) == "address_catalog"
    assert access_group(offer, SearchRequest(query="творог", catalog_only=False)) == "delivery_confirmed"
    assert offer.stock is None and offer.nutrition.fiber is None
    assert offer.nutrition.basis == "100g" and offer.nutrition.protein == 16
    assert result.truncated and result.status == "partial"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["different", "demo", "nonexact", "coords", "contextcoords", "closed", "currency", "supermarket"])
async def test_address_or_service_mismatch_prevents_catalog_request(change):
    selected = context()
    if change == "different":
        selected["address"]["house"] = "1Ак4"
    elif change == "demo":
        selected["address"]["isDemoLavka"] = True
    elif change == "nonexact":
        selected["address"]["isExact"] = False
    elif change == "coords":
        selected["address"]["lat"] = 55.9
    elif change == "contextcoords":
        selected["location"] = [37.7, 55.9]
    elif change == "closed":
        selected["service"]["isClosed"] = True
    elif change == "currency":
        selected["service"]["currency"] = "USD"
    else:
        selected["depotType"] = "supermarket"
    page = FakePage(selected=selected)
    result = await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    assert not page.requests and result.offers == []
    assert result.status == "partial" and "PRIVATE" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_explicit_availability_and_layout_exclude_mixed_retail():
    products = [product("p"), product("missing", available=None), product("false", available=False),
                product("string", available="true"), product("super"), product("retail", retailSlug="another"), product("no_layout")]
    items = [layout("p"), layout("missing"), layout("false"), layout("string"),
             layout("super", depotType="supermarket", isSupermarket=True), layout("retail")]
    details = {p["id"]: p for p in products}
    page = FakePage(products=products, items=items, details=details)
    result = await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    assert [o.id for o in result.offers] == ["p", "missing", "false", "string"]
    assert [o.availability for o in result.offers] == ["confirmed", "unknown", "unavailable", "unknown"]
    assert all(o.stock is None for o in result.offers)
    assert all(r["body"].get("productId") not in ("super", "retail", "no_layout") for r in page.requests)


def test_nutrition_uses_explicit_denominator_and_does_not_invent_fiber():
    milk = product_nutrition(traits("per100ml", calories=44, protein=3.1, fat=1.5), "ml")
    assert milk.basis == "100ml" and milk.kcal == 44 and milk.protein == 3.1 and milk.fiber is None
    curd = product_nutrition(traits("per100g", calories=89, protein=8.5, fat=4.5, carbohydrate=3.5))
    assert curd.basis == "100g" and curd.carbs == 3.5
    assert product_nutrition({"options": {"ingredients": {"pfcTraits": [{"id": "protein", "value": 20}]}}}).basis == "unknown"
    kj = traits(calories=400, protein=10)
    kj["options"]["ingredients"]["pfcTraits"][0]["unit"] = "кДж"
    assert product_nutrition(kj).kcal is None


@pytest.mark.asyncio
async def test_delivery_conditions_do_not_claim_fixed_checkout_fee():
    page = FakePage()
    result = await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    offer = result.offers[0]
    assert offer.delivery_fee_rub is None and offer.minimum_order_rub == 0
    assert offer.delivery_quote.courier_fee_rub == 94 and offer.delivery_quote.robot_fee_rub is None
    assert offer.delivery_quote.free_delivery_from_rub == 2150 and offer.delivery_quote.quoted_at
    assert offer.delivery_quote.quote_context == "service_conditions"
    assert metrics(offer, SearchRequest(query="творог"))["checkout_total_rub"] is None


def test_supermarket_containers_cannot_promote_regular_children():
    assert regular_product_ids([
        {"type": "container", "depotType": "supermarket", "items": [layout("wrong")]},
        {"type": "container", "isSupermarket": True, "items": [layout("also_wrong")]},
        {"type": "container", "items": [layout("right")]},
    ]) == {"right"}


@pytest.mark.asyncio
async def test_non_courier_root_fee_is_not_labeled_as_courier_price():
    selected = context()
    selected["service"]["defaultDeliveryMethod"] = "rover"
    page = FakePage(selected=selected)
    result = await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    assert result.offers[0].delivery_quote.courier_fee_rub is None


@pytest.mark.asyncio
async def test_wrong_detail_cannot_replace_search_price_or_nutrition():
    page = FakePage(details={"p": product("another", currentPrice=1, **traits(calories=10, protein=99))})
    result = await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    offer = result.offers[0]
    assert offer.price_rub == 90 and offer.nutrition.protein is None
    assert any("идентификатор" in w for w in offer.warnings)


@pytest.mark.asyncio
async def test_non_json_or_captcha_response_is_sanitized():
    class Challenged(FakePage):
        async def evaluate(self, script, arg=None):
            if script == READ_CONTEXT:
                return context()
            return {"status": 403, "data": {"type": "captcha", "error": "PRIVATE-TOKEN"}}
    with pytest.raises(NeedsLogin) as exc:
        await Lavka(FakeTransport(Challenged())).search(SearchRequest(query="творог"))
    assert "PRIVATE" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,data", [(404, None), (200, None), (500, {"error": "PRIVATE-TOKEN"}),
                                        (403, {"error": "PRIVATE-TOKEN"}), (429, None), (401, {"code": "INVALID_CSRF_TOKEN"})])
async def test_invalid_api_response_is_not_mislabeled_as_login(status, data):
    class Invalid(FakePage):
        async def evaluate(self, script, arg=None):
            return context() if script == READ_CONTEXT else {"status": status, "data": data}
    with pytest.raises(RuntimeError) as exc:
        await Lavka(FakeTransport(Invalid())).search(SearchRequest(query="творог"))
    assert not isinstance(exc.value, NeedsLogin) and "PRIVATE" not in str(exc.value)


@pytest.mark.asyncio
async def test_every_search_reloads_and_reads_current_prices():
    page = FakePage()
    provider = Lavka(FakeTransport(page))
    first = await provider.search(SearchRequest(query="творог"))
    page.details["p"] = product(currentPrice=110, available=False)
    second = await provider.search(SearchRequest(query="творог"))
    assert page.reloads == 2 and first.offers[0].price_rub == 90 and second.offers[0].price_rub == 110
    assert second.offers[0].availability == "unavailable" and not second.offers[0].cache_hit


def test_robot_base_tariff_is_not_reported_as_discounted_offer():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is only needed to exercise the pure page-extraction JavaScript")
    expected = context()
    service = {**expected["service"], "roverAvailability": "available", "deliveryMethods": {"rover": True},
               "roverDeliveryInfo": {"pricingConditions": {"deliveryCost": 60},
                                     "deliveryConditions": [{"type": "delivery", "shortName": "0 ₽", "thresholdValue": 0}]}}
    scripts = {"storedehydratedstate-data": {"currentAddress": expected["address"],
                "depotLocation": {"locationArr": expected["location"]}, "storage": {}, "serviceInfo": {"regular": service}}}
    harness = """const fs=require('node:fs'); const scripts=JSON.parse(fs.readFileSync(0,'utf8'));
    globalThis.document={getElementById:id=>scripts[id]?{textContent:JSON.stringify(scripts[id])}:null};
    globalThis.window={};const result=(""" + READ_CONTEXT + ")();process.stdout.write(JSON.stringify(result));"
    result = subprocess.run([node, "-e", harness], input=json.dumps(scripts), text=True, capture_output=True, check=True)
    extracted = json.loads(result.stdout)
    assert extracted["service"]["robotFee"] is None
    assert extracted["service"]["robotAvailable"] is True
    assert extracted["service"]["pricingConditions"]["deliveryCost"] == 94


@pytest.mark.asyncio
async def test_available_robot_is_visible_with_unknown_promotional_fee():
    selected = context()
    selected["service"]["robotAvailable"] = True
    page = FakePage(selected=selected)
    result = await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    quote = result.offers[0].delivery_quote
    assert quote.robot_available is True and quote.robot_fee_rub is None
    assert any("роботом доступна" in warning for warning in result.offers[0].warnings)


@pytest.mark.parametrize("cookie,expected", [("lavka__auth-proxy-ct=PRIVATE%2FPROXY", True),
                                            ("lavka__auth-proxy-ct=older", False),
                                            ("other_lavka__auth-proxy-ct=PRIVATE%2FPROXY", False)])
def test_native_initialization_compares_exact_cookie_without_returning_token(cookie, expected):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is only needed to exercise the pure page-extraction JavaScript")
    fixture = {"cookie": cookie, "token": "PRIVATE/PROXY"}
    harness = """const fs=require('node:fs');const fixture=JSON.parse(fs.readFileSync(0,'utf8'));
    globalThis.window={__PAGE_PROPS__:{authProxyCsrfToken:fixture.token}};globalThis.document={cookie:fixture.cookie};
    process.stdout.write(JSON.stringify((""" + WAIT_NATIVE_INIT + ")()));"
    result = subprocess.run([node, "-e", harness], input=json.dumps(fixture), text=True, capture_output=True, check=True)
    assert json.loads(result.stdout) is expected and "PRIVATE" not in result.stdout


def test_native_csrf_retry_keeps_jws_and_all_secret_values_inside_page():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is only needed to exercise the pure page-extraction JavaScript")
    harness = r"""const calls=[];let cookie='';
    const props={authProxyCsrfToken:'PRIVATE-OLD',csrfToken:'PRIVATE-BFF'};
    globalThis.window={__PAGE_PROPS__:props};globalThis.document={
      getElementById:id=>id==='storedehydratedstate-data'?{textContent:JSON.stringify({data:{jwsToken:'PRIVATE-JWS'}})}:null,
      get cookie(){return cookie},set cookie(value){cookie=value}};
    globalThis.fetch=async(url,options)=>{
      calls.push({url,options:JSON.parse(JSON.stringify(options))});
      if(calls.length===1)return {status:401,json:async()=>({code:'INVALID_CSRF_TOKEN'}),headers:{get:()=>null}};
      if(calls.length===2)return {status:200,ok:true,json:async()=>({sk:'PRIVATE-NEW'}),headers:{get:()=>null}};
      return {status:200,json:async()=>({cacheProducts:[],layoutItems:[]}),headers:{get:()=>null}};
    };
    (async()=>{const output=await (""" + FETCH_JSON + r""")({url:'https://lavka.yandex.ru/api/v1/providers/search/v3/lavka',body:{text:'творог'}});
      process.stdout.write(JSON.stringify({output,checks:{count:calls.length,
        refreshGet:calls[1].url==='/api/v2/csrf_token'&&calls[1].options.method==='GET'&&calls[1].options.body===undefined,
        credentials:calls.every(c=>c.options.credentials==='include'&&c.options.cache==='no-store'),
        jws:calls.every(c=>c.options.headers['X-Yandex-Jws']==='PRIVATE-JWS'),
        retriedToken:calls[2].options.headers['X-Csrf-Token']==='PRIVATE-NEW',
        unchangedBff:calls[2].options.headers['X-Csrf-Token-Bff']==='PRIVATE-BFF',
        unchangedBody:calls[0].options.body===calls[2].options.body,
        propsUpdated:props.authProxyCsrfToken==='PRIVATE-NEW',
        cookieUpdated:cookie.startsWith('lavka__auth-proxy-ct=PRIVATE-NEW; Path=/; Secure; Expires=')
      }}));})();"""
    result = subprocess.run([node, "-e", harness], text=True, capture_output=True, check=True)
    data = json.loads(result.stdout)
    assert data["checks"].pop("count") == 3 and all(data["checks"].values())
    assert data["output"]["status"] == 200 and "PRIVATE" not in result.stdout


@pytest.mark.asyncio
async def test_initialization_timeout_does_not_request_another_login():
    class NotHydrated(FakePage):
        async def wait_for_function(self, *args, **kwargs):
            raise TimeoutError("PRIVATE-TOKEN")
    page = NotHydrated()
    with pytest.raises(RuntimeError) as exc:
        await Lavka(FakeTransport(page)).search(SearchRequest(query="творог"))
    assert not isinstance(exc.value, NeedsLogin) and "PRIVATE" not in str(exc.value)
    assert "Повторный вход не запрашивается" in str(exc.value) and not page.requests


@pytest.mark.parametrize("startup,expected", [
    ({"featureFlags": {"trustedUser": True}}, "true"),
    ({"featureFlags": {"trustedUser": False}}, "false"),
    ({"featureFlags": {"trustedUser": "true"}}, None),
    ({}, None),
    ({"featureFlags": {"trustedUser": True}, "depots": [
        {"isSupermarket": True, "featureFlags": {"trustedUser": True}},
        {"depotCustomTags": ["lavka_offline"], "featureFlags": {"trustedUser": True}},
        {"isSupermarket": False, "featureFlags": {"trustedUser": False}},
    ]}, "false"),
])
def test_trusted_user_header_comes_only_from_server_boolean_for_selected_depot(startup, expected):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is only needed to exercise the pure page-extraction JavaScript")
    fixture = {"startup": startup, "expected": expected}
    harness = r"""const fs=require('node:fs');const fixture=JSON.parse(fs.readFileSync(0,'utf8'));
    globalThis.window={__PAGE_PROPS__:{authProxyCsrfToken:'PRIVATE-PROXY',csrfToken:'PRIVATE-BFF'}};
    globalThis.document={getElementById:id=>id==='storedehydratedstate-data'?{textContent:JSON.stringify({
      startup:fixture.startup,storage:{},data:{jwsToken:'PRIVATE-JWS'}})}:null};
    let matches=false;
    globalThis.fetch=async(url,options)=>{
      const header=options.headers['X-Grocery-Trusted-User'];
      matches=fixture.expected===null?header===undefined:header===fixture.expected;
      return {status:200,json:async()=>({cacheProducts:[],layoutItems:[]}),headers:{get:()=>null}};
    };
    (async()=>{const output=await (""" + FETCH_JSON + r""")({url:'https://lavka.yandex.ru/api/v1/providers/search/v3/lavka',body:{text:'творог'}});
      process.stdout.write(JSON.stringify({matches,output}));})();"""
    result = subprocess.run([node, "-e", harness], input=json.dumps(fixture), text=True, capture_output=True, check=True)
    data = json.loads(result.stdout)
    assert data["matches"] and data["output"]["status"] == 200 and "PRIVATE" not in result.stdout


@pytest.mark.parametrize("query_data", [{}, {"data": {"depotId": "WRAPPED"}},
                                      {"depotId": "INCOMPLETE", "currency": "RUB"},
                                      {"depotId": "INCOMPLETE", "currency": "RUB", "depotAddress": "Wrong", "isOpen": None}])
def test_incomplete_matching_service_query_does_not_mask_complete_mode_snapshot(query_data):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is only needed to exercise the pure page-extraction JavaScript")
    expected = context()
    scripts = {"storedehydratedstate-data": {"currentAddress": expected["address"],
               "depotLocation": {"locationArr": expected["location"]}, "storage": {},
               "serviceInfo": {"regular": expected["service"]}},
               "__react_query_state__-data": {"queries": [{
                   "queryKey": ["CommonServiceInfo", "regular", *expected["location"], None],
                   "state": {"data": query_data}}]}}
    harness = """const fs=require('node:fs'); const scripts=JSON.parse(fs.readFileSync(0,'utf8'));
    globalThis.document={getElementById:id=>scripts[id]?{textContent:JSON.stringify(scripts[id])}:null};
    globalThis.window={};const result=(""" + READ_CONTEXT + ")();process.stdout.write(JSON.stringify(result));"
    result = subprocess.run([node, "-e", harness], input=json.dumps(scripts), text=True, capture_output=True, check=True)
    extracted = json.loads(result.stdout)
    selected, error = verify_context(extracted, SearchRequest(query="творог"))
    assert error is None and selected == "Москва, Амурская улица, 1Ак3"
    assert extracted["service"]["depotId"] == "2023102403" and not extracted["serviceQueryMatches"]
    assert "PRIVATE" not in result.stdout
