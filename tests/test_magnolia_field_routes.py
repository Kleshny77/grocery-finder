import json
import sqlite3

import httpx
import pytest

from grocery import list_workflow, magnolia_field_store, wishlist
from grocery.catalog_labels import apply_product_labels
from grocery.magnolia_field_store import FIELD_SCOPE, MagnoliaProductFields
from grocery.models import Nutrition, Offer
from tests.test_globus_label_routes import install_search_product_route
from tests.test_magnolia_category import CATEGORY, category_api, category_request
from tests.test_magnolia_fields import (FieldSource, install_source, new_engine, stored_prices, submit_fields)


@pytest.fixture(autouse=True)
def block_unmocked_retailer_requests(monkeypatch):
    send = httpx.AsyncClient.send

    async def guarded(client,request,*args,**kwargs):
        assert request.url.host == 'test' or isinstance(client._transport,httpx.MockTransport)
        return await send(client,request,*args,**kwargs)

    monkeypatch.setattr(httpx.AsyncClient,'send',guarded)


async def setup_category(runtime,monkeypatch):
    source = FieldSource()
    install_source(monkeypatch,source)
    engine = await new_engine(runtime,source)
    request = category_request(CATEGORY)
    await engine.search(request)
    result = await engine.run_source('magnolia',request.model_copy(update={'refresh':False}))
    original = result.offers[0].model_copy(deep=True)
    assert original.nutrition.basis == 'unknown'
    sid = engine._save_snapshot(request,[result.model_copy(deep=True)])
    cursor, = engine.catalog_queue.rows()
    return engine,source,request,result,original,sid,cursor


def assert_fields(product,original):
    assert product.model_dump(exclude={'nutrition','metrics','cache_hit'}) == original.model_dump(
        exclude={'nutrition','metrics','cache_hit'})
    assert product.nutrition.kcal == 42 and product.nutrition.protein == 3
    assert product.nutrition.fat == 0 and product.nutrition.fiber is None
    assert product.metrics['nutrition_observation']['scope'] == FIELD_SCOPE
    photo = product.metrics['product_photo']
    assert photo['verification']['state'] == 'working' and photo['verification']['sha256']
    assert photo['scope'] == FIELD_SCOPE and photo['cache_hit'] is True


@pytest.mark.asyncio
async def test_magnolia_audited_fields_reach_cached_fresh_product_and_saved_routes_without_rewriting_trade(tmp_path,monkeypatch):
    engine,source,request,result,original,sid,cursor = await setup_category(tmp_path,monkeypatch)
    snapshot = engine._get_snapshot(sid)
    snapshot_before = [row.model_dump_json() for row in snapshot.results]
    wish_jobs = None
    try:
        async with category_api(engine) as api:
            app = api._transport.app
            install_search_product_route(app,engine)
            first = await api.get(f'/api/search/{sid}/product',params={'source':'magnolia','offer_id':original.id})
            assert first.json()['product']['nutrition']['basis'] == 'unknown'
            audit = await submit_fields(api,cursor['id'])
            assert audit['field_coverage']['nutrition']['confirmed'] == 1
            engine.shopping.write('lists','saved',{'id':'saved','name':'Тест','request':request.model_dump(),
                'items':[{'id':'one','offer':original.model_dump(),'quantity':1,'selected':False,'purchased':True}]})
            list_workflow.install(app,engine)
            wish_jobs = wishlist.install(app,engine)
            wishes = app.state.wishlist
            token = wishes.register('saved',[original.model_dump()],'Тест')
            wishes.import_selection('saved',token,[wishlist.key_of(original.model_dump())],1)
            paths = [engine.shopping.path,wishes.path,engine.price_history.path,tmp_path/'catalog-progress.sqlite3']
            saved_bytes = {path:path.read_bytes() for path in paths}
            calls = list(source.calls)
            history = stored_prices(engine)

            cached = await engine.run_source('magnolia',request.model_copy(update={'refresh':False}))
            assert cached.cache_hit
            assert_fields(cached.offers[0],original)

            async def fetch(source_id,req):
                assert source_id == 'magnolia'
                return result.model_copy(deep=True,update={'cache_hit':False})

            monkeypatch.setattr(engine,'_fetch_source',fetch)
            fresh = await engine.run_source('magnolia',request)
            assert_fields(fresh.offers[0],original)
            assert fresh.offers[0].observed_at == original.observed_at

            response = await api.get(f'/api/search/{sid}/product',params={'source':'magnolia','offer_id':original.id})
            product = Offer.model_validate(response.raise_for_status().json()['product'])
            assert_fields(product,original)
            listed = (await api.get('/api/lists/saved')).raise_for_status().json()['items'][0]
            assert_fields(Offer.model_validate(listed['offer']),original)
            assert listed['selected'] is False and listed['purchased'] is True
            wish = (await api.get('/api/wishlist')).raise_for_status().json()['items'][0]
            assert_fields(Offer.model_validate(wish['original']),original)
            assert wish['selected_offer'] == original.model_dump()
            assert source.calls == calls and stored_prices(engine) == history
            assert all(path.read_bytes() == value for path,value in saved_bytes.items())
            assert [row.model_dump_json() for row in snapshot.results] == snapshot_before
    finally:
        if wish_jobs:
            await wish_jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault',['pack','store','address','coordinates','channel','context','path','basis','expired','generation'])
async def test_magnolia_product_api_does_not_apply_fields_to_unconfirmed_variant_or_expired_proof(tmp_path,monkeypatch,fault):
    engine,source,request,result,original,sid,cursor = await setup_category(tmp_path,monkeypatch)
    try:
        async with category_api(engine) as api:
            install_search_product_route(api._transport.app,engine)
            await submit_fields(api,cursor['id'])
            candidate = original.model_copy(deep=True)
            if fault == 'pack': candidate = candidate.model_copy(update={'name':'Молоко 101 800 г','amount':800})
            elif fault == 'store': candidate.store.id = '10';candidate.id = '10:101'
            elif fault == 'address': candidate.store.address = 'Москва, Другой дом 5'
            elif fault == 'coordinates': candidate.store.latitude += .1
            elif fault == 'channel': candidate.sales_channel = 'magnolia_online_pickup'
            elif fault == 'context': candidate.store_context_verified = False
            elif fault == 'path': candidate.url = 'https://shop.mgnl.ru/catalog/moloko_drugoy_101/'
            elif fault == 'basis': candidate.price_basis = 'kg'
            elif fault == 'expired':
                clock = magnolia_field_store.time()
                monkeypatch.setattr(magnolia_field_store,'time',lambda:clock+86401)
            elif fault == 'generation':
                with sqlite3.connect(tmp_path/'catalog-progress.sqlite3') as db:
                    key,raw = db.execute('SELECT key,data FROM passes').fetchone()
                    data = json.loads(raw);data['started_at'] += 1
                    db.execute('UPDATE passes SET data=? WHERE key=?',(json.dumps(data),key))
            sid = engine._save_snapshot(request,[result.model_copy(deep=True,update={'offers':[candidate]})])
            calls = list(source.calls)
            response = await api.get(f'/api/search/{sid}/product',params={'source':'magnolia','offer_id':candidate.id})
            product = response.raise_for_status().json()['product']
            assert product['nutrition']['basis'] == 'unknown'
            assert not (product['metrics'].get('product_photo') or {}).get('verification')
            assert product['price_rub'] == candidate.price_rub and product['observed_at'] == candidate.observed_at
            assert source.calls == calls
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_projection_preserves_current_live_label_and_expires_its_own_supplement(tmp_path,monkeypatch):
    engine,source,request,result,original,sid,cursor = await setup_category(tmp_path,monkeypatch)
    try:
        async with category_api(engine) as api:
            await submit_fields(api,cursor['id'])
        store = MagnoliaProductFields(tmp_path)
        live = original.model_copy(update={'nutrition':Nutrition(basis='100g',kcal=100,protein=10,fat=0,carbs=15),
            'metrics':original.metrics|{'nutrition_observation':{'scope':'selected_store_product_detail',
                'source_url':original.url,'observed_at':original.observed_at,'cache_hit':False}}})
        assert store.apply(live).nutrition == live.nutrition
        enriched = store.apply(original)
        assert_fields(enriched,original)
        clock = magnolia_field_store.time()
        monkeypatch.setattr(magnolia_field_store,'time',lambda:clock+86401)
        expired = apply_product_labels(tmp_path,[enriched])[0]
        assert expired.nutrition.basis == 'unknown' and 'nutrition_observation' not in expired.metrics
        assert 'product_photo' not in expired.metrics
        assert_fields(enriched,original)
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_photo_and_label_keep_independent_original_expiry_times(tmp_path,monkeypatch):
    from grocery.catalog_progress import card_observed_time

    engine,source,request,result,original,sid,cursor = await setup_category(tmp_path,monkeypatch)
    try:
        async with category_api(engine) as api:
            await submit_fields(api,cursor['id'])
        store = MagnoliaProductFields(tmp_path)
        enriched = store.apply(original)
        origin = enriched.metrics['nutrition_observation']
        photo = enriched.metrics['product_photo']
        before = enriched.model_dump_json()
        detail_time = card_observed_time(origin['observed_at'])
        photo_time = card_observed_time(photo['verification']['checked_at'])
        assert detail_time < photo_time and photo['observed_at'] == origin['observed_at']
        monkeypatch.setattr(magnolia_field_store,'time',lambda:(detail_time+photo_time)/2+86400)
        projected = store.apply(enriched)
        assert projected.nutrition.basis == 'unknown'
        assert projected.metrics['product_photo']['verification'] == photo['verification']
        assert projected.observed_at == original.observed_at and enriched.model_dump_json() == before
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_magnolia_missing_or_damaged_local_ledger_is_read_only_and_fail_open(tmp_path,monkeypatch):
    engine,source,request,result,original,sid,cursor = await setup_category(tmp_path,monkeypatch)
    try:
        missing = MagnoliaProductFields(tmp_path/'missing')
        assert missing.apply(original) is original and not missing.path.exists()
        damaged = tmp_path/'damaged'
        damaged.mkdir()
        path = damaged/'catalog-progress.sqlite3'
        path.write_bytes(b'broken local database')
        assert MagnoliaProductFields(damaged).apply(original) is original
        assert path.read_bytes() == b'broken local database'
    finally:
        await engine.transport.close()
