from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import httpx
import pytest

from grocery.budget import BudgetClient
from grocery.engine import Engine
from grocery.lenta import parse_product
from grocery.models import SearchRequest, SourceResult, Store
from tests.test_magnolia_category import category_api
from tests.test_product_media import png


STORE = Store(id="326", name="Лента", address="Москва, Измайловский проезд, 3, стр. 2",
              latitude=55.8, longitude=37.7, distance_m=50)
SKU = "516648"
TITLE = "Сыр КИПРИНО Томленое молоко 50%, без змж, весовой"
IMAGE = f"https://cdn.api.lenta.com/resample/webp/900x900/photo/{SKU}/package.png"
INTEGRATION = "integration.api.lenta.com"
CDN = "cdn.api.lenta.com"


def exact_card(*, sku=SKU, store=STORE, title=TITLE, image=IMAGE):
    return {"id": int(sku), "storeId": int(store.id), "name": title,
            "features": {"isWeight": True}, "weight": {"net": 300},
            "images": [{"pathLarge": image}]}


def listed_offer(*, sku=SKU, store=STORE, title=TITLE, image=IMAGE, stamp=None):
    raw = exact_card(sku=sku, store=store, title=title, image=image)
    raw["prices"] = {"cost": 112499, "price": 33750, "costRegular": 149999, "priceRegular": 45000,
                     "isLoyaltyCardPrice": True}
    stamp = stamp or (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    offer = parse_product(raw, store, stamp, "сыр")
    assert offer is not None
    return offer


def save_search(engine, *offers):
    request = SearchRequest(query="сыр", sources=["lenta"], allow_loyalty=True, location={
        "address": STORE.address, "latitude": STORE.latitude, "longitude": STORE.longitude, "radius_m": 100,
    })
    search_id = engine._save_snapshot(request, [SourceResult(source="lenta", status="ok", offers=list(offers))])
    return f"/api/search/{search_id}/lenta-photo-audits", search_id, request


def reference(offer):
    return {"source": offer.source, "offer_id": offer.id, "store_id": offer.store.id,
            "sales_channel": offer.sales_channel}


@pytest.mark.asyncio
async def test_saved_lenta_category_reads_exact_cards_without_refetching_prices(tmp_path):
    import time
    from grocery.background_maintenance import prepare_catalog_attempt
    from grocery.catalog_progress import CatalogProgress
    from grocery.lenta_category_fields import category_field_coverage, saved_category

    sku_without_price = '527671'
    other_image = IMAGE.replace(SKU,sku_without_price)
    address = STORE.address
    location = {'address':address,'latitude':STORE.latitude,'longitude':STORE.longitude,'radius_m':100}
    calls = []

    def upstream(request):
        assert request.method == 'GET'
        if request.url.path == '/v1/stores':
            return httpx.Response(200,json={'stores':[{'id':'1378','address':address,'lat':STORE.latitude,
                                                      'long':STORE.longitude,'type':'supermarket'}]})
        if request.url.path == '/v1/stores/nearest/hub':
            return httpx.Response(200,json={'hubs':[{'id':326,'aliasId':1378,'address':address,
                                                   'shopType':'SM','distance':0}]})
        if request.url.path.endswith('/categories'):
            return httpx.Response(200,json={'categories':[{'id':128,'parentId':0,'level':1,'name':'Молоко'}]})
        if request.url.host == INTEGRATION:
            assert request.url.params['stores'] == STORE.id and request.url.params['channel'] == 'locc'
            first = exact_card() | {'categoryId':128,'prices':{'cost':112499,'price':33750}}
            second = exact_card(sku=sku_without_price,title='Сыр Маасдам весовой',image=other_image) | {'categoryId':128}
            if request.url.path.endswith('/items'):
                return httpx.Response(200,json={'items':[first,second],'total':2})
            calls.append(request.url.path)
            if request.url.path.endswith('/'+SKU):
                return httpx.Response(200,json=first | {'count':11,'saleLimit':{'maxSaleQuantity':11,'minSaleQuantity':1}})
            assert request.url.path.endswith('/'+sku_without_price)
            return httpx.Response(200,json=second | {'name':'Сыр  Маасдам весовой',
                                                    'count':0,'saleLimit':{'maxSaleQuantity':0,'minSaleQuantity':1}})
        calls.append(str(request.url))
        return httpx.Response(200,content=png() if str(request.url)==IMAGE else png(b'\0\x00\x00\x00'),
                              headers={'Content-Type':'image/png'})

    async with local_api(tmp_path,upstream) as (engine,api):
        async def submit(data):
            result = (await api.post('/api/catalog-queue/continue',json=data)).raise_for_status().json()
            while result.get('status') == 'running':
                result = (await api.get('/api/catalog-queue/jobs/'+result['job_id'])).raise_for_status().json()
            return result

        listing = await submit({'lenta_category':{'store_id':STORE.id,'category_id':128,'location':location}})
        assert listing['unique_products_read'] == 2
        cursor = engine.catalog_queue.get(listing['queue_id'])
        progress = CatalogProgress(tmp_path)
        original = saved_category(progress,cursor)
        assert len(original['sku_prices']) == 1
        plan = prepare_catalog_attempt(tmp_path,{})
        assert plan['source'] == 'lenta' and plan['request']['lenta_field_limit'] == 8
        stale = await submit(plan['request'] | {'expected_last_attempt':cursor['last_attempt']-1})
        assert stale['status'] == 'catalog_generation_changed' and not calls
        checked = await submit(plan['request'])
        assert checked['retailer_requests'] == len(calls) == 4
        fields = checked['catalog_field_coverage']
        assert fields['price']['confirmed'] == 1
        assert fields['working_photo']['confirmed'] == fields['exact_name']['confirmed'] == fields['availability']['confirmed'] == 2
        assert checked['freshness']['catalog_availability'] == {'available':1,'unavailable':1,'unknown':0}
        assert not checked['physical_shelf_verified'] and fields['nutrition']['confirmed'] == 0
        reread, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
        assert reread['catalog_field_coverage'] == fields
        assert saved_category(progress,engine.catalog_queue.get(cursor['id'])) == original
        later = category_field_coverage(tmp_path,[original],time.time()+600)[original['key']]
        assert later['catalog_field_coverage']['availability']['confirmed'] == 0
        assert later['catalog_field_coverage']['working_photo']['confirmed'] == 2
        repeated = await submit(plan['request'])
        assert repeated['retailer_requests'] == 0 and len(calls) == 4
        assert prepare_catalog_attempt(tmp_path,{}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['confirmed', 'unknown', 'wrong_branch'])
async def test_exact_lenta_pickup_refresh_preserves_saved_price_and_limits_requests(tmp_path, monkeypatch, outcome):
    import time

    from grocery.catalog_progress import CatalogProgress
    from grocery.lenta_category_fields import photo_targets, saved_category
    from grocery.lenta_photos import LentaPhotos

    address = STORE.address
    location = {'address':address,'latitude':STORE.latitude,'longitude':STORE.longitude,'radius_m':100}
    old_stamp = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    listed = exact_card() | {'categoryId':128,'prices':{'cost':112499,'price':33750}}
    calls = []

    def upstream(request):
        path = request.url.path
        if path == '/v1/stores':
            return httpx.Response(200,json={'stores':[{'id':'1378','address':address,'lat':STORE.latitude,
                                                      'long':STORE.longitude,'type':'supermarket'}]})
        if path == '/v1/stores/nearest/hub':
            return httpx.Response(200,json={'hubs':[{'id':326,'aliasId':1378,'address':address,
                                                   'shopType':'SM','distance':0}]})
        if path.endswith('/categories'):
            return httpx.Response(200,json={'categories':[{'id':128,'parentId':0,'level':1,'name':'Молоко'}]})
        if path.endswith('/items'):
            return httpx.Response(200,json={'items':[listed],'total':1})
        assert request.url.host == INTEGRATION and request.url.params['stores'] == STORE.id
        assert path.endswith('/'+SKU)
        calls.append(path)
        card = listed | {'prices':{'cost':109999,'price':33000}}
        if outcome != 'unknown':
            card |= {'count':0,'saleLimit':{'maxSaleQuantity':0,'minSaleQuantity':1}}
        if outcome == 'wrong_branch':
            card['storeId'] = 9999
        return httpx.Response(200,json=card)

    async with local_api(tmp_path,upstream) as (engine,api):
        async def submit(body, key):
            result = (await api.post('/api/catalog-queue/continue',json=body,
                                     headers={'Idempotency-Key':key})).raise_for_status().json()
            job_id = result['job_id']
            while result.get('status') == 'running':
                result = (await api.get('/api/catalog-queue/jobs/'+job_id)).raise_for_status().json()
            return result | {'job_id':job_id}

        with monkeypatch.context() as earlier:
            earlier.setattr('grocery.lenta_catalog.now', lambda: old_stamp)
            listed_result = await submit({'lenta_category':{'store_id':STORE.id,'category_id':128,
                                          'location':location}},'lenta-old-listing')
        cursor = engine.catalog_queue.get(listed_result['queue_id'])
        progress = CatalogProgress(tmp_path)
        original = saved_category(progress,cursor)
        target, = photo_targets(original).values()
        store = LentaPhotos(tmp_path)
        store.record_category_card(target,listed | {'count':2,'saleLimit':{'maxSaleQuantity':2,'minSaleQuantity':1}},old_stamp)
        proof = {'state':'working','url':IMAGE,'mime':'image/png','checked_at':old_stamp,
                 'sha256':sha256(png()).hexdigest()}
        assert store.record_target(target,proof,old_stamp,[IMAGE])
        saved = store.category_cards([target.identity()],time.time())[target.identity()]
        fields = {'queue_id':cursor['id'],'expected_last_attempt':cursor['last_attempt'],
                  'lenta_field_limit':1,'lenta_field_sku':SKU,'max_requests':8}
        wrong = await submit(fields | {'lenta_field_sku':'999999'},'lenta-unknown-target')
        assert wrong['status'] == 'lenta_pickup_sku_unknown' and not calls
        generation = await submit(fields | {'expected_last_attempt':cursor['last_attempt']-1},'lenta-old-generation')
        assert generation['status'] == 'catalog_generation_changed' and not calls
        result = await submit(fields,'lenta-exact-target')
        repeated = await submit(fields,'lenta-exact-target')
        assert result['job_id'] == repeated['job_id']
        assert result['retailer_requests'] == result['request_budget']['used'] == result['request_budget']['limit'] == 1
        assert len(calls) == 1
        assert saved_category(progress,engine.catalog_queue.get(cursor['id'])) == original
        assert store.lookup([target.identity()],time.time())[target.identity()] == [proof]
        new = store.category_cards([target.identity()],time.time())[target.identity()]
        later = await submit(fields,'lenta-exact-target-again')
        assert later['retailer_requests'] == 0 and len(calls) == 1
        if outcome == 'confirmed':
            assert result['status'] == 'lenta_pickup_read'
            assert result['catalog_field_coverage']['availability']['confirmed'] == 1
            assert new['published_availability'] == 'unavailable' and new['observed_at'] > saved['observed_at']
            assert later['status'] == 'lenta_pickup_already_current'
        else:
            assert result['status'] == 'lenta_pickup_unconfirmed'
            assert result['catalog_field_coverage']['availability']['confirmed'] == 0
            assert new == saved
            assert later['status'] == 'lenta_pickup_backoff'


@pytest.mark.asyncio
@pytest.mark.parametrize('modified,expected_state,expected_requests', [
    ({},'reused',1),
    ({'image':IMAGE.replace('package.png','new-gallery.png')},'photo_set_changed',1),
    ({'title':TITLE.replace('50%','45%')},'context_unverified',1),
])
async def test_lenta_category_reuses_bytes_only_after_exact_second_branch_card(tmp_path, modified, expected_state,
                                                                         expected_requests):
    from dataclasses import replace
    import time
    from grocery.lenta_photos import LentaPhotos, audit_photo_targets, offer_target

    secondary = STORE.model_copy(update={'id':'327','address':'Москва, Измайловский проезд, 4'})
    donor = listed_offer()
    checked_at = datetime.now(timezone.utc).isoformat()
    decoded = {'state':'working','url':IMAGE,'mime':'image/png','sha256':sha256(png()).hexdigest(),
               'checked_at':checked_at}
    store = LentaPhotos(tmp_path)
    assert store.record(donor,decoded,donor.observed_at)
    clock = time.time()
    source_target = replace(offer_target(donor),listing_time=clock-60)
    store.record_category_card(source_target,exact_card() | {
        'count':50,'saleLimit':{'maxSaleQuantity':50,'minSaleQuantity':1}},checked_at)
    recipient = listed_offer(store=secondary)
    target = replace(offer_target(recipient),listing_time=clock-30)
    assert store.apply_offers([recipient]) == [recipient]

    def upstream(request):
        assert request.url.host == INTEGRATION and request.url.params['stores'] == secondary.id
        card = exact_card(store=secondary,**modified)
        return httpx.Response(200,json=card | {'count':0,'saleLimit':{'maxSaleQuantity':0,'minSaleQuantity':1}})

    async with local_api(tmp_path,upstream) as (engine,_):
        result = await audit_photo_targets(engine,[target],record_cards=True)
    assert result['retailer_requests'] == expected_requests
    assert result['items'][SKU]['state'] == expected_state
    if not modified:
        assert result['items'][SKU]['photo'] == decoded
        assert result['items'][SKU]['reused_photo_from_other_branch']
        projected, = store.apply_offers([recipient])
        assert projected.metrics['product_photo']['verification'] == decoded
        assert projected.price_rub == recipient.price_rub and projected.observed_at == recipient.observed_at
        later = recipient.model_copy(update={'observed_at':(datetime.now(timezone.utc)+timedelta(seconds=1)).isoformat()})
        assert store.apply_offers([later]) == [later]
    else:
        projected, = store.apply_offers([recipient])
        assert projected.metrics['product_photo'] == recipient.metrics['product_photo']
    if expected_state!='context_unverified':
        assert store.category_cards([target.identity()],time.time())[target.identity()]['published_availability']=='unavailable'
        projected, = store.apply_offers([recipient])
        assert projected.metrics['catalog_availability']['state'] == 'unavailable'
    else:
        assert projected == recipient
    assert not store.lookup([target.identity()],time.time())


@pytest.mark.asyncio
@pytest.mark.parametrize('age,with_limits', [(1,True),(301,True),(1,False)])
async def test_product_route_reuses_only_verified_pickup_availability(tmp_path, age, with_limits):
    from fastapi import FastAPI
    from grocery.lenta_photos import LentaPhotos, offer_target
    from tests.test_globus_label_routes import install_search_product_route

    checked = datetime.now(timezone.utc)-timedelta(seconds=age)
    listed = listed_offer(stamp=(checked-timedelta(hours=2)).isoformat())
    peer = listed_offer(store=STORE.model_copy(update={'id':'327'}),stamp=listed.observed_at)
    card = exact_card() | {'count':12}
    if with_limits:
        card['saleLimit'] = {'minSaleQuantity':1,'maxSaleQuantity':12}
    store = LentaPhotos(tmp_path)
    store.record_category_card(offer_target(listed),card,checked.isoformat())

    def upstream(request):
        pytest.fail(f'Reading saved availability contacted {request.url.host}')

    async with local_api(tmp_path,upstream) as (engine,_):
        _,search_id,_ = save_search(engine,listed,peer)
        app = FastAPI()
        install_search_product_route(app,engine)
        async with httpx.AsyncClient(base_url='http://local',transport=httpx.ASGITransport(app=app)) as api:
            path = f'/api/search/{search_id}/product'
            result = (await api.get(path,params=reference(listed))).raise_for_status().json()
            other = (await api.get(path,params=reference(peer))).raise_for_status().json()
    assert 'catalog_availability' not in other
    assert result['product']['observed_at'] == listed.observed_at
    assert result['product']['price_rub'] == listed.price_rub
    assert result['product']['availability'] == 'unknown'
    assert result['product']['stock'] is None
    if with_limits:
        status = result['catalog_availability']
        assert status['state'] == 'available' and status['fresh'] is (age < 300)
        assert status['observed_at'] == checked.isoformat()
        assert status['physical_stock_verified'] is False
    else:
        assert 'catalog_availability' not in result


@pytest.mark.asyncio
async def test_product_recovers_only_a_working_gallery_bound_to_the_exact_pickup_card(tmp_path):
    import time
    from fastapi import FastAPI
    from grocery.lenta_photos import LentaPhotos, offer_target
    from tests.test_globus_label_routes import install_search_product_route

    clock = time.time()
    def stamp(seconds):
        return datetime.fromtimestamp(clock-seconds,timezone.utc).isoformat()

    original = listed_offer(stamp=stamp(120)).model_copy(update={'metrics':{}})
    peer = original.model_copy(update={'store':STORE.model_copy(update={'id':'327'})})
    target = offer_target(original)
    photo = {'state':'working','url':IMAGE,'mime':'image/png','sha256':sha256(png()).hexdigest(),
             'checked_at':stamp(25)}
    store = LentaPhotos(tmp_path)
    assert store.record_target(target,photo,stamp(30),[IMAGE])
    # A verified image alone and a card older than the listing both lack the current branch association.
    assert store.apply_offers([original]) == [original]
    store.record_category_card(offer_target(original.model_copy(update={'observed_at':stamp(180)})),exact_card(),stamp(150))
    assert store.apply_offers([original]) == [original]
    store.record_category_card(target,exact_card(),stamp(30))

    def upstream(request):
        pytest.fail(f'Reading saved gallery evidence contacted {request.url.host}')

    async with local_api(tmp_path,upstream) as (engine,_):
        _,search_id,_ = save_search(engine,original,peer)
        app = FastAPI()
        install_search_product_route(app,engine)
        async with httpx.AsyncClient(base_url='http://local',transport=httpx.ASGITransport(app=app)) as api:
            path = f'/api/search/{search_id}/product'
            product = (await api.get(path,params=reference(original))).raise_for_status().json()['product']
            other = (await api.get(path,params=reference(peer))).raise_for_status().json()['product']
    assert 'product_photo' not in other['metrics']
    assert product['metrics']['product_photo']['verification'] == photo
    assert product['observed_at'] == original.observed_at and product['price_rub'] == original.price_rub

    previously_projected, = store.apply_offers([original])
    store.record_category_card(target,exact_card(image=IMAGE.replace('package.png','replacement.png')),stamp(10))
    assert store.apply_offers([previously_projected]) == [original]


@asynccontextmanager
async def local_api(runtime, upstream):
    engine = Engine(runtime)
    await engine.transport.http.aclose()
    engine.transport.http = BudgetClient(transport=httpx.MockTransport(upstream))
    try:
        async with category_api(engine) as api:
            yield engine, api
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_lenta_list_prefers_verified_gallery_frame_to_old_thumbnail(tmp_path):
    from grocery.lenta_photos import LentaPhotos
    from grocery.list_workflow import Media
    from grocery.product_media import attach_photo

    original = listed_offer()
    alternate = IMAGE.replace('package.png','side.png')
    attach_photo(original,original.id,original.name,[IMAGE,alternate],original.observed_at)
    sample = png()
    proof = {'state':'working','url':alternate,'mime':'image/png','sha256':sha256(sample).hexdigest(),
             'checked_at':datetime.now(timezone.utc).isoformat()}
    store = LentaPhotos(tmp_path)
    assert store.record(original,proof,original.observed_at)
    updated, = store.apply_offers([original])
    assert updated.metrics['product_photo']['images'] == [alternate,IMAGE]

    def upstream(request):
        body = sample if str(request.url)==alternate else png(b'\x00\x00\x00\x00')
        return httpx.Response(200,content=body,headers={'Content-Type':'image/png'})

    async with local_api(tmp_path,upstream) as (engine,_):
        media = Media(engine)
        cached = await media.download(original,IMAGE)
        assert cached is not None
        media.save(original,{'id':original.id,'name':original.name,'images':[IMAGE],**cached})
        assert media.cached(original)['primary_url']==IMAGE
        current = media.cached(updated)
        assert current['primary_url']==alternate and current['cached_image'] is None
        assert await media.download(updated,IMAGE) is None
        assert await media.download(updated,alternate)


@pytest.mark.asyncio
async def test_exact_lenta_photo_survives_without_price_and_reuses_bound_proof(tmp_path):
    from grocery.lenta_photos import LentaPhotos

    calls = []

    def upstream(request):
        calls.append(request)
        assert request.method == "GET"
        if request.url.host == INTEGRATION:
            assert request.url.path == f"/catalog/v1/items/{SKU}"
            assert dict(request.url.params) == {"stores": STORE.id, "channel": "locc", "retailBrand": "lo"}
            return httpx.Response(200, json=exact_card())
        assert str(request.url) == IMAGE
        return httpx.Response(200, content=png(), headers={"Content-Type": "image/png"})

    original = listed_offer()
    async with local_api(tmp_path, upstream) as (engine, api):
        url, search_id, request = save_search(engine, original)
        result = (await api.post(url, json={"items": [reference(original)]})).raise_for_status().json()
        item = result["items"][SKU]
        assert item["state"] == "working"
        proof = item["photo"]
        assert proof["url"] == IMAGE
        assert proof["sha256"] == sha256(png()).hexdigest()
        assert datetime.fromisoformat(proof["checked_at"]) > datetime.fromisoformat(original.observed_at)
        assert result["retailer_requests"] == 2
        assert [request.url.host for request in calls] == [INTEGRATION, CDN]

        updated, = LentaPhotos(tmp_path).apply_offers([original])
        assert updated.metrics["product_photo"]["verification"] == proof
        assert updated.model_dump(exclude={"metrics"}) == original.model_dump(exclude={"metrics"})
        assert updated.metrics["weight_price"] == original.metrics["weight_price"]

        snapshot = engine._get_snapshot(search_id)
        assert snapshot.results[0].offers[0].model_dump() == original.model_dump()
        comparison = engine._comparison(request, snapshot.results, search_id)
        comparison_item = next(row for group in comparison["groups"].values() for row in group if row["id"] == SKU)
        assert comparison_item["metrics"]["product_photo"]["verification"] == proof
        assert comparison_item["observed_at"] == original.observed_at
        assert comparison_item["price_rub"] == original.price_rub
        assert comparison_item["availability"] == original.availability

        repeat = (await api.post(url, json={"items": [reference(original)]})).raise_for_status().json()
        assert repeat["items"][SKU]["state"] == "reused"
        assert repeat["items"][SKU]["photo"] == proof
        assert repeat["retailer_requests"] == 0
        assert len(calls) == 2

    different_id = STORE.model_copy(update={"id": "327"})
    different_address = STORE.model_copy(update={"address": "Москва, Измайловский проезд, 5"})
    different_offers = [
        listed_offer(image=IMAGE.replace("package.png", "new.png")),
        listed_offer(title=TITLE.replace("50%", "45%")),
        listed_offer(store=different_id),
        listed_offer(store=different_address),
        original.model_copy(update={"store_context_verified": False}),
    ]
    assert all("verification" not in candidate.metrics["product_photo"]
               for candidate in LentaPhotos(tmp_path).apply_offers(different_offers))


@pytest.mark.asyncio
@pytest.mark.parametrize(("changes", "state"), [
    ({"id": 527671}, "context_unverified"),
    ({"storeId": 327}, "context_unverified"),
    ({"name": TITLE.replace("50%", "45%")}, "context_unverified"),
    ({"isWeight": False}, "context_unverified"),
    ({"images": []}, "photo_not_published"),
    ({"images": [{"pathLarge": IMAGE.replace(SKU,"123456")}]}, "photo_url_unverified"),
    ({"images": [{"pathLarge": IMAGE.replace("package.png", "new.png")}]}, "photo_set_changed"),
])
async def test_lenta_photo_mismatched_exact_card_never_fetches_cdn(tmp_path, changes, state):
    card = exact_card() | changes
    calls = []

    def upstream(request):
        calls.append(request.url.host)
        assert request.url.host == INTEGRATION
        return httpx.Response(200, json=card)

    original = listed_offer()
    async with local_api(tmp_path, upstream) as (engine, api):
        url, _, _ = save_search(engine, original)
        result = (await api.post(url, json={"items": [reference(original)]})).raise_for_status().json()
        assert result["items"][SKU]["state"] == state
        assert result["retailer_requests"] == 1
        assert calls == [INTEGRATION]


@pytest.mark.asyncio
async def test_lenta_photo_audit_rejects_untrusted_inputs_and_respects_access_denial(tmp_path):
    calls = []

    def upstream(request):
        calls.append((request.url.host, request.url.path))
        return httpx.Response(403)

    original = listed_offer()
    second = listed_offer(sku="527671", title="Сыр VARDEVAAL Маасдам с козьим молоком 45%, без змж, весовой",
                          image=IMAGE.replace(SKU, "527671"))
    other_store = listed_offer(store=STORE.model_copy(update={"id": "327"}))
    ref = reference(original)
    async with local_api(tmp_path, upstream) as (engine, api):
        url, _, _ = save_search(engine, original, second, other_store)
        for invalid_items in (
            [dict(ref, photo={"state": "working"})],
            [ref, ref],
            [ref, reference(other_store)],
            [dict(ref, source="magnit")],
            [dict(ref, sales_channel="direct")],
        ):
            assert (await api.post(url, json={"items": invalid_items})).is_client_error
        assert not calls

        result = (await api.post(url, json={"items": [ref, reference(second)]})).raise_for_status().json()
        assert result["items"] == {SKU: {"state": "access_refused", "http_status": 403}}
        assert result["retailer_requests"] == 1
        assert result["retry_after"] > datetime.now(timezone.utc).timestamp()
        retry = (await api.post(url, json={"items": [reference(second)]})).raise_for_status().json()
        assert retry["status"] == "backoff"
        assert retry["retailer_requests"] == 0
        assert calls == [(INTEGRATION, f"/catalog/v1/items/{SKU}")]


@pytest.mark.asyncio
async def test_lenta_photo_audit_blocks_a_shared_image_across_audit_batches(tmp_path):
    from grocery.lenta_photos import LentaPhotos

    other_sku = '527671'
    other_title = 'Сыр VARDEVAAL Маасдам с козьим молоком 45%, без змж, весовой'
    other_image = IMAGE.replace(SKU,other_sku)
    cards = {SKU:exact_card(),other_sku:exact_card(sku=other_sku,title=other_title,image=other_image)}

    def upstream(request):
        if request.url.host == INTEGRATION:
            return httpx.Response(200,json=cards[request.url.path.rsplit('/',1)[1]])
        return httpx.Response(200,content=png(),headers={'Content-Type':'image/png'})

    original = listed_offer()
    other = listed_offer(sku=other_sku,title=other_title,image=other_image)
    async with local_api(tmp_path,upstream) as (engine, api):
        url, _, _ = save_search(engine,original,other)
        first = (await api.post(url,json={'items':[reference(original)]})).raise_for_status().json()
        assert first['items'][SKU]['state'] == 'working'
        first_proof, = LentaPhotos(tmp_path).apply_offers([original])
        assert 'verification' in first_proof.metrics['product_photo']
        second = (await api.post(url,json={'items':[reference(other)]})).raise_for_status().json()
        assert second['items'][other_sku] == {'state':'proof_conflict'}
        assert all('verification' not in offer.metrics['product_photo']
                   for offer in LentaPhotos(tmp_path).apply_offers([first_proof,other]))


@pytest.mark.asyncio
async def test_gallery_proofs_keep_front_image_and_reuse_all_verified_angles(tmp_path):
    from grocery.lenta_photos import LentaPhotos

    urls = [IMAGE,IMAGE.replace('package.png','label.png'),IMAGE.replace('package.png','extra.png')]
    photos = {url:png(bytes((0,index,255,255))) for index,url in enumerate(urls)}
    calls = []

    def upstream(request):
        calls.append(str(request.url))
        if request.url.host == INTEGRATION:
            return httpx.Response(200,json=exact_card() | {'images':[{'pathLarge':url} for url in urls]})
        return httpx.Response(200,content=photos[str(request.url)],headers={'Content-Type':'image/png'})

    original = listed_offer()
    original.metrics['product_photo']['images'] = urls
    async with local_api(tmp_path,upstream) as (engine, api):
        path, _, _ = save_search(engine,original)
        body = {'items':[reference(original)]}
        first = (await api.post(path,json=body)).raise_for_status().json()
        assert first['retailer_requests'] == 2
        assert first['items'][SKU]['photo']['url'] == IMAGE
        gallery = (await api.post(path,json=body | {'gallery':True})).raise_for_status().json()
        assert gallery['retailer_requests'] == 3
        assert [photo['url'] for photo in gallery['items'][SKU]['photos']] == urls
        assert gallery['items'][SKU]['state'] == 'working'
        repeat = (await api.post(path,json=body | {'gallery':True})).raise_for_status().json()
        assert repeat['items'][SKU]['state'] == 'reused'
        assert repeat['retailer_requests'] == 0 and len(calls) == 5

    store = LentaPhotos(tmp_path)
    updated, = store.apply_offers([original])
    assert updated.metrics['product_photo']['verification'] == first['items'][SKU]['photo']
    proof = gallery['items'][SKU]['photos'][1]
    assert store.label_photo(STORE.id,SKU,proof['url'],proof['sha256'])[1] == proof
    assert store.label_photo('327',SKU,proof['url'],proof['sha256']) is None


@pytest.mark.asyncio
async def test_gallery_continues_after_three_photos_shared_by_two_skus(tmp_path):
    from grocery.lenta_photos import LentaPhotos
    from grocery.product_media import attach_photo

    original = listed_offer()
    urls = [IMAGE.replace('package.png',f'frame-{index}.png') for index in range(5)]
    images = {url:png(bytes((0,index,255,255))) for index,url in enumerate(urls)}
    attach_photo(original,original.id,original.name,urls,original.observed_at)
    other_sku = '527671'
    other = listed_offer(sku=other_sku,title='Сыр Маасдам весовой',image=IMAGE.replace(SKU,other_sku))
    duplicate_urls = [url.replace(SKU,other_sku) for url in urls[:3]]
    attach_photo(other,other.id,other.name,duplicate_urls,other.observed_at)
    store = LentaPhotos(tmp_path)
    for duplicate,url in zip(duplicate_urls,urls[:3],strict=True):
        assert store.record(other,{
            'state':'working','url':duplicate,'mime':'image/png','sha256':sha256(images[url]).hexdigest(),
            'checked_at':datetime.now(timezone.utc).isoformat(),
        },other.observed_at)

    def upstream(request):
        if request.url.host == INTEGRATION:
            return httpx.Response(200,json=exact_card() | {'images':[{'pathLarge':url} for url in urls]})
        return httpx.Response(200,content=images[str(request.url)],headers={'Content-Type':'image/png'})

    async with local_api(tmp_path,upstream) as (engine,api):
        path,_,_ = save_search(engine,original)
        body = {'items':[reference(original)],'gallery':True}
        first = (await api.post(path,json=body)).raise_for_status().json()
        assert first['retailer_requests']==4 and first['items'][SKU]['state']=='proof_conflict'
        second = (await api.post(path,json=body)).raise_for_status().json()
        assert second['retailer_requests']==3
        assert second['items'][SKU]['candidate_count']==5
        assert [photo['url'] for photo in second['items'][SKU]['photos']]==urls[3:]
        third = (await api.post(path,json=body)).raise_for_status().json()
        assert third['retailer_requests']==0 and third['items']==second['items']
