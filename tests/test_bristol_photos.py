"""Native photo links remain candidates until their public bytes are verified."""
import hashlib
import io
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from PIL import Image

from grocery.bristol import Bristol, category_listing_card, native_product_photo
from grocery.bristol_photos import BristolPhotos, audit, category_targets
from grocery.budget import Budget, BudgetClient, BudgetExceeded, current_budget
from grocery.catalog_progress import CatalogProgress
from grocery.models import SearchRequest, now
from grocery.product_media import image_url, saved_photo, verify_photo


PHOTO = ('https://api.mobile.bristol.ru/rails/active_storage/blobs/redirect/'
         + 'public-id--' + 'a' * 40 + '/00000000-0000-0000-0000-000000000001.png')
CDN = 'https://prod-cdn.mobile.bristol.ru/images/' + 'a' * 28 + '?' + urlencode({
    'X-Amz-Algorithm': 'AWS4-HMAC-SHA256', 'X-Amz-Credential': 'fixture/20261205/region/s3/aws4_request',
    'X-Amz-Date': '20261205T000000Z', 'X-Amz-Expires': '300', 'X-Amz-Signature': 'b' * 64,
    'X-Amz-SignedHeaders': 'host', 'response-content-type': 'image/png'})
NAME = 'Сливки ПРОСТОКВАШИНО 10% 205Г'
SHOP = {'id': 661, 'number': 'branch-a', 'name': 'Тестовая улица, 9',
        'lat': 55.8, 'lon': 37.75, 'store_status': 'opened', 'community_id': 12}


def product(**changes):
    return {'id': 8172, 'name': NAME, 'main_photo': PHOTO,
            'prices': {'regular_price': 74.99}, **changes}


async def search(tmp_path, *, row=None, mismatch=None):
    provider = Bristol(SimpleNamespace(runtime=tmp_path))
    calls = []

    async def api(path, **params):
        calls.append((path, params))
        if path.endswith('/by_square'):
            return {'shops': [SHOP]}
        if path.endswith('/shops/661'):
            return {'shop': {**SHOP, 'number': 'branch-b' if mismatch == 'card' else 'branch-a'}}
        assert path == '/api/v3/products/search'
        assert params['shop_number'] == SHOP['number'] and params['community_id'] == SHOP['community_id']
        assert params['products_without_shop'] is False
        data = {'products_count': 1, 'promo_products': [product() if row is None else row]}
        if mismatch == 'envelope':
            data['shop_number'] = 'branch-b'
        if mismatch == 'row':
            data['promo_products'][0]['shop_number'] = 'branch-b'
        return data

    async def with_worker(operation):
        return await operation()

    provider.api, provider.with_worker = api, with_worker
    result = await provider.search(SearchRequest(query='сливки', location={
        'latitude': SHOP['lat'], 'longitude': SHOP['lon'], 'radius_m': 100}))
    return result, calls


@pytest.mark.asyncio
async def test_normal_search_serializes_bound_native_candidate_without_claiming_verified_bytes(tmp_path):
    result, calls = await search(tmp_path)
    offer, = result.offers
    raw = result.model_dump(mode='json')['offers'][0]
    assert offer.id == offer.catalog_product_id == '8172'
    assert offer.store.id == 'branch-a' and offer.store_context_verified
    assert offer.price_rub == 74.99 and offer.amount == 205 and offer.amount_unit == 'g'
    assert offer.stock is None and offer.availability == 'unknown'
    assert offer.nutrition.basis == 'unknown' and offer.nutrition.kcal is None
    assert raw['metrics']['product_photo'] == {
        'source': 'bristol', 'sku': '8172', 'name': NAME, 'images': [PHOTO],
        'observed_at': offer.observed_at, 'status': 'exact_package'}
    assert saved_photo(offer) == raw['metrics']['product_photo']
    assert 'verification' not in raw['metrics']['product_photo']
    assert 'photo_observation' not in raw['metrics']
    assert result.catalog_price_evidence[0].metrics['product_photo'] == raw['metrics']['product_photo']
    # Metadata attachment performs no image or detail requests.
    assert [path for path, _ in calls] == [
        '/api/v3/shops/by_square', '/api/v2/shops/661', '/api/v3/products/search']


@pytest.mark.asyncio
@pytest.mark.parametrize('mismatch', ['card', 'envelope', 'row'])
async def test_wrong_store_does_not_publish_candidate_or_price(tmp_path, mismatch):
    result, _ = await search(tmp_path, mismatch=mismatch)
    assert not result.offers and not result.catalog_price_evidence
    assert not result.browser_evidence['pagination']
    assert result.browser_evidence['branches'][0]['stop_reason'] == 'store_context_unverified'


@pytest.mark.parametrize('changes,sku,name', [
    ({}, '8173', NAME),
    ({'id': True}, '1', NAME),
    ({}, '8172', NAME.replace('205Г', '200Г')),
    ({'name': 'Сливки ПРОСТОКВАШИНО'}, '8172', 'Сливки ПРОСТОКВАШИНО'),
    ({'main_photo': {'public_url': PHOTO}}, '8172', NAME),
])
def test_native_photo_requires_exact_sku_name_and_known_package(changes, sku, name):
    assert native_product_photo(product(**changes), sku, name) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('url', [
    PHOTO.replace('api.mobile.bristol.ru', 'cdn.example.org'),
    PHOTO.replace('api.mobile.bristol.ru', 'api.mobile.bristol.ru.example.org'),
    PHOTO.replace('https://', 'http://'),
    PHOTO.replace('https://', 'https://user@'),
    PHOTO + '?download=1', PHOTO + '#fragment',
    PHOTO.replace('/blobs/redirect/', '/unrelated/'),
    PHOTO.replace('.png', '.svg'),
])
async def test_unapproved_url_drops_only_photo_and_keeps_native_price(tmp_path, url):
    result, _ = await search(tmp_path, row=product(main_photo=url))
    offer, = result.offers
    assert offer.price_rub == 74.99 and offer.store_context_verified
    assert 'product_photo' not in offer.metrics and saved_photo(offer) is None
    assert image_url('bristol', url) is None


def test_category_card_retains_candidate_without_price_stock_or_working_photo():
    stamp = now()
    card = category_listing_card(product(prices={}, remnants_amount=2), stamp)
    assert card['photo_candidate'] == PHOTO and card['observed_at'] == stamp
    assert card['package_amount'] == 205 and card['package_unit'] == 'g'
    assert card['published_availability'] == 'unknown'
    assert 'price_rub' not in card and 'working_photo' not in card and 'nutrition' not in card
    assert 'photo_candidate' not in category_listing_card(product(main_photo='https://example.org/photo.png'), stamp)


@pytest.mark.asyncio
async def test_category_audit_counts_matching_distinct_images_after_reopening(tmp_path, monkeypatch):
    from grocery import bristol_photos

    second_url = PHOTO.replace('000000000001.png', '000000000002.png')
    listing = [product(), product(id=8173, name=NAME.replace('205Г', '400Г'), main_photo=second_url)]
    published = {'category_id':135, 'title':'Молочные продукты', 'slug':'milk', 'head_verified':False}
    store = {'id':'661', 'address':'Тестовая улица, 9'}
    progress = CatalogProgress(tmp_path)

    def save_pass():
        stamp = now()
        cards = {str(item['id']): category_listing_card(item, stamp) for item in listing}
        return progress.record('bristol', store, 'direct', 'категория 135', cards,
                               scope='published_product_category', sku_card_observations=cards,
                               published_category=published)

    row = save_pass()
    targets = category_targets(row)
    calls = []

    async def verify(http, source, url):
        assert source == 'bristol'
        calls.append(url)
        return {'state':'working', 'url':url, 'mime':'image/png', 'sha256':'a' * 64, 'checked_at':now()}

    monkeypatch.setattr(bristol_photos, 'verify_photo', verify)
    assert (await audit(tmp_path, row['key'], 1))['confirmed_working'] == 1
    fields = CatalogProgress(tmp_path).rows()[0]['catalog_field_coverage']
    assert calls == [PHOTO]
    assert fields['working_photo'] == {'confirmed':1,'total':2}
    assert fields['availability'] == {'confirmed':0,'total':2}
    assert fields['assortment']['total'] is None

    assert (await audit(tmp_path, row['key'], 1))['confirmed_working'] == 0
    assert calls == [PHOTO, second_url]
    assert CatalogProgress(tmp_path).rows()[0]['catalog_field_coverage']['working_photo']['confirmed'] == 0

    # A new package with the same URL cannot reuse the original proof.
    listing[0]['name'] = NAME.replace('205Г', '250Г')
    save_pass()
    assert CatalogProgress(tmp_path).rows()[0]['catalog_field_coverage']['working_photo']['confirmed'] == 1

    photos = BristolPhotos(tmp_path)
    assert photos.save(targets['8173'], {'state':'not_found', 'checked_at':now()})
    assert CatalogProgress(tmp_path).rows()[0]['catalog_field_coverage']['working_photo']['confirmed'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('status,body,mime,expected', [
    (200, None, 'image/png', 'working'),
    (200, b'<html>Access check</html>', 'image/png', 'invalid_image'),
    (302, b'', 'image/png', 'unverified'),
])
async def test_explicit_photo_verification_requires_decoded_bytes_and_never_follows_redirect(status, body, mime, expected):
    if body is None:
        with Image.new('RGB', (1, 1), 'white') as image, io.BytesIO() as data:
            image.save(data, format='PNG')
            body = data.getvalue()
    calls = []

    def handle(request):
        calls.append(request)
        assert str(request.url) == PHOTO
        return httpx.Response(status, content=body, headers={
            'Content-Type': mime, 'Location': 'https://unknown-storage.example/image.png'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
        proof = await verify_photo(http, 'bristol', PHOTO)
    assert proof['state'] == expected and len(calls) == 1
    if expected == 'working':
        assert proof['url'] == PHOTO and proof['sha256'] == hashlib.sha256(body).hexdigest()
    else:
        assert set(proof) == {'state', 'checked_at'}


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [1, 2])
async def test_one_native_cdn_redirect_consumes_own_budget_and_saves_only_original_url(limit):
    with Image.new('RGB', (1, 1), 'white') as image, io.BytesIO() as data:
        image.save(data, format='PNG')
        body = data.getvalue()
    calls = []

    def handle(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(302, headers={'Location': CDN})
        assert str(request.url) == CDN
        return httpx.Response(200, content=body, headers={'Content-Type': 'image/png'})

    budget = Budget(limit)
    token = current_budget.set(budget)
    try:
        async with BudgetClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
            if limit == 1:
                with pytest.raises(BudgetExceeded):
                    await verify_photo(http, 'bristol', PHOTO)
            else:
                proof = await verify_photo(http, 'bristol', PHOTO)
                assert proof == {'state': 'working', 'checked_at': proof['checked_at'], 'url': PHOTO,
                                 'mime': 'image/png', 'sha256': hashlib.sha256(body).hexdigest()}
                assert CDN not in str(proof)
    finally:
        current_budget.reset(token)
    assert len(calls) == budget.used == limit
    assert image_url('bristol', CDN) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('target', [
    CDN.replace('prod-cdn.mobile.bristol.ru', 'cdn.example.org'),
    CDN.replace('prod-cdn.mobile.bristol.ru', 'prod-cdn.mobile.bristol.ru.example.org'),
    CDN.replace('https://', 'http://'), CDN.replace('https://', 'https://user@'),
    CDN.replace('/images/', '/other/'), CDN.replace('a' * 28, 'a' * 27, 1),
    CDN + '#fragment', CDN + '&unknown=value', CDN + '&X-Amz-Date=duplicate',
    CDN.partition('?')[0],
])
async def test_unknown_redirect_is_not_requested_or_saved(target):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(302, headers={'Location': target})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
        proof = await verify_photo(http, 'bristol', PHOTO)
    assert proof == {'state': 'unverified', 'checked_at': proof['checked_at']} and len(calls) == 1


@pytest.mark.asyncio
async def test_second_redirect_stops_without_a_third_request():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(302, headers={'Location': CDN})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
        proof = await verify_photo(http, 'bristol', PHOTO)
    assert proof['state'] == 'unverified' and len(calls) == 2
    assert set(proof) == {'state', 'checked_at'}


@pytest.mark.asyncio
@pytest.mark.parametrize('hop', [0, 1])
@pytest.mark.parametrize('status,headers', [
    (401, {}), (403, {}), (429, {}), (302, {'Retry-After': '60'}),
    (200, {'Retry-After': '60'}), (503, {'Retry-After': '60'}),
])
async def test_access_refusal_on_either_hop_stops_photo_verification(hop, status, headers):
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) <= hop:
            return httpx.Response(302, headers={'Location': CDN})
        return httpx.Response(status, content=b'do not decode', headers={'Location': CDN, **headers})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
        with pytest.raises(httpx.HTTPStatusError) as failure:
            await verify_photo(http, 'bristol', PHOTO)
    assert failure.value.response.status_code == status and len(calls) == hop + 1
