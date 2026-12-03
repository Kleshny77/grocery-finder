from types import SimpleNamespace
import httpx
import pytest

from grocery.budget import BudgetExceeded
from grocery.kb_mobile import KBMobile, shop_offer, CatalogError
from grocery.models import SearchRequest, Store


STORE = Store(id='3743488', name='К&Б', address='ул. Амурская, 1А, к. 2',
    latitude=55.807897, longitude=37.758755, distance_m=97)
PRODUCT = dict(product_id=32988, name='Мороженое Мишка на полюсе', measure='100 г', price=1, hidden_price=True)
SHOP = dict(shop_id=21126, name=STORE.address, latitude=STORE.latitude, longitude=STORE.longitude, price='59.99')


def test_only_exact_branch_price_is_used_and_city_price_never_substituted():
    offer = shop_offer(PRODUCT, SHOP, STORE, '21126', '2026-11-15T10:00:00Z')
    assert offer.price_rub == 59.99 and offer.unit_price == 599.9
    assert offer.store_context_verified and offer.stock is None and offer.nutrition.basis == 'unknown'
    for change in [dict(price=0), dict(price=None), dict(hidden_price=True), dict(shop_id=17508),
                   dict(name='ул. Амурская, 1А, к. 3'), dict(latitude=55.9)]:
        assert shop_offer(PRODUCT, dict(SHOP, **change), STORE, '21126', 'now') is None


@pytest.mark.asyncio
async def test_public_directories_are_joined_and_hidden_prices_stay_separate(tmp_path):
    def web(request):
        return httpx.Response(200, json=[dict(id=STORE.id, shopNum='21126', address=STORE.address,
            lat=STORE.latitude, lng=STORE.longitude)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(web)) as http:
        class Reader(KBMobile):
            async def get(self, client, route, **params):
                if 'shops/find' in route:
                    return {'shops':[dict(SHOP, city_id=664)]}
                if 'products/search' in route:
                    assert params.get('city_id') == 664 and 'shop_id' not in params
                    return [PRODUCT, dict(PRODUCT, product_id=10, name='Мороженое без раскрытой цены')]
                if '/32988/' in route:
                    assert params == {'shop_ids[0]':'21126'}
                    return dict(PRODUCT, shops=[SHOP], measure=32988)  # Retailer's broken where_buy measure.
                return dict(product_id=10, name='Мороженое без раскрытой цены', shops=[dict(SHOP, price=None,hidden_price=True)])
        result = await Reader(SimpleNamespace(runtime=tmp_path, http=http)).read_catalog(None, SearchRequest(query='мороженое'))
    assert len(result.offers) == 1 and result.offers[0].amount == 100
    assert result.offers[0].store.id == STORE.id and result.read_method == 'api'
    evidence = result.browser_evidence
    assert evidence['branches'][0]['matched'] == 1 and evidence['hidden_price_count'] == 1
    assert evidence['unpriced_products'][0]['store_ids'] == [STORE.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped_by_budget", [False, True])
async def test_later_failure_keeps_prior_confirmed_prices_without_inventing_rest(tmp_path, stopped_by_budget):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(503))) as http:
        class Reader(KBMobile):
            async def get(self, client, route, **params):
                if 'shops/find' in route:return {'shops':[SHOP]}
                if 'products/search' in route:return [PRODUCT, dict(PRODUCT, product_id=10)]
                if '/32988/' in route:return dict(PRODUCT, shops=[SHOP])
                if stopped_by_budget:
                    raise BudgetExceeded('catalog request limit')
                raise CatalogError('read refused')
        result = await Reader(SimpleNamespace(runtime=tmp_path, http=http)).read_catalog(None, SearchRequest(query='мороженое'))
    assert result.status == 'partial' and len(result.offers) == 1
    assert result.offers[0].store.id == 'mobile:21126'
    if stopped_by_budget:
        assert result.error_code == 'request_budget'
        assert result.browser_evidence['checked_products'] == 1
        assert result.browser_evidence['branches'][0]['state'] == 'offers'
    else:
        assert result.browser_evidence['failed_products'] == ['10']


@pytest.mark.asyncio
@pytest.mark.parametrize('expired_status', [401, 205])
async def test_expired_anonymous_session_is_renewed_once_and_saved_privately(tmp_path, expired_status):
    import json
    calls = []
    def handler(request):
        calls.append(request.method)
        if request.method == 'POST':
            assert request.url.path == '/api/v1/users/registration/'
            assert 'Authorization' not in request.headers and not request.content
            return httpx.Response(201, json={'success':True,'result':{'access_token':'test-only-guest-token'}})
        if len(calls) == 1:return httpx.Response(expired_status)
        assert request.headers['Authorization'] == 'Bearer test-only-guest-token'
        return httpx.Response(200, json={'success':True,'result':{'shops':[]}})
    reader = KBMobile(SimpleNamespace(runtime=tmp_path))
    reader.session, reader.renewed = {'user_agent':'test'}, False
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={'Authorization':'Bearer expired'}) as client:
        assert await reader.get(client, '/v1/shops/find_by_city/664') == {'shops':[]}
    assert calls == ['GET','POST','GET'] and reader.path.stat().st_mode & 0o777 == 0o600
    assert json.loads(reader.path.read_text())['access_token'] == 'test-only-guest-token'


@pytest.mark.asyncio
async def test_205_uses_token_returned_by_service_for_same_endpoint(tmp_path):
    import json
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == 'GET'
        if len(calls) == 1:
            return httpx.Response(205, json={'success': True, 'result': {
                'access_token': 'test-only-rotated-token', 'refreshed_token': True}})
        assert request.headers['Authorization'] == 'Bearer test-only-rotated-token'
        return httpx.Response(200, json={'success': True, 'result': {'shops': []}})

    reader = KBMobile(SimpleNamespace(runtime=tmp_path))
    reader.session, reader.renewed = {'access_token': 'test-only-old-token'}, False
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await reader.get(client, '/v1/products/32988/where_buy/664', **{'shop_ids[0]': '21126'}) == {'shops': []}
    assert len(calls) == 2 and calls[0].url == calls[1].url
    assert reader.path.stat().st_mode & 0o777 == 0o600
    assert json.loads(reader.path.read_text())['access_token'] == 'test-only-rotated-token'
