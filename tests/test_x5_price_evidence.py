"""Addressed X5 prices survive display relevance without extra native reads."""
import ast
from copy import deepcopy
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from grocery.engine import Engine
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import x5_window_details, x5_window_stock
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest
from grocery.price_history import key as price_key
from grocery.shopping_api import install
from grocery.x5 import PyaterochkaScoped
from tests.test_x5_detail_progress import NativeDetails, request


class Prices(NativeDetails):
    def __init__(self,fault=None):
        super().__init__()
        self.off_query = self.ids[-2]
        self.names[self.off_query] = 'Кефир Тестовый 200 г'
        self.fault = fault
        self.bad_detail = {'variant':'variant','detail_branch':'store','detail_sku':'sku'}.get(fault)

    async def get(self,url,*,params):
        data = await super().get(url,params=params)
        if url.endswith('/search'):
            if self.fault == 'branch':
                data['store_id'] = 'T002'
            for row in data['products']:
                if row['plu'] == self.ids[0]:
                    row['image_links'] = {'normal':['https://catalog-images.x5static.net/index.jpg']}
                if row['plu'] != self.off_query:
                    continue
                if self.fault == 'conditional_price': row['prices'] = [{'placement_type':'personal','value':'1'}]
                elif self.fault == 'invalid_price': row['prices'] = {'regular':'not-a-price'}
                elif self.fault == 'unit': row['uom'] = 'кг'
                elif self.fault == 'item_branch': row['store_id'] = 'T002'
        return data


class Stock(Prices):
    async def get(self,url,*,params):
        data = await super().get(url,params=params)
        if url.endswith('/search'):
            for row in data['products']:
                sku = row['plu']
                if sku in self.ids[:2]:
                    row.update(stock=5,is_available=True)
                elif sku == self.off_query:
                    row.update(stock=0,is_available=True)
                elif sku == self.ids[-1]:
                    row['is_available'] = True
                else:
                    row['stock_limit'] = 99
        elif '/products/' in url:
            data.pop('stock',None)
            data.pop('is_available',None)
            if url.endswith('/'+self.ids[1]):
                data['is_available'] = False
        return data


def install_server_reads(app,engine,jobs):
    # Use the actual handlers without importing the module's production Engine.
    path = Path(__file__).parents[1]/'grocery/server.py'
    tree = ast.parse(path.read_text())
    names = {'search','search_catalog_prices'}
    functions = [node for node in tree.body if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in names]
    for node in functions:
        node.decorator_list = []
    namespace = {'__package__':'grocery','engine':engine,'jobs':jobs,'HTTPException':HTTPException,'SearchRequest':SearchRequest}
    exec(compile(ast.fix_missing_locations(ast.Module(body=functions,type_ignores=[])),str(path),'exec'),namespace)
    app.post('/api/search')(namespace['search'])
    app.get('/api/search/{search_id}/catalog-prices')(namespace['search_catalog_prices'])


@pytest.fixture(autouse=True)
def reject_external_http(monkeypatch):
    send = httpx.AsyncClient.send

    async def local_only(client,req,*args,**kwargs):
        assert req.url.host == 'test'
        return await send(client,req,*args,**kwargs)

    monkeypatch.setattr(httpx.AsyncClient,'send',local_only)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault',[None,'conditional_price','invalid_price','unit','branch','item_branch',
                                 'variant','detail_branch','detail_sku'])
async def test_normal_api_persists_exact_window_prices_while_visible_search_stays_relevant(tmp_path,monkeypatch,fault):
    engine = Engine(tmp_path)
    native = Prices(fault)
    engine.transport.x5_json = native.get
    observed = []

    async def fetch(source,req):
        assert source == 'pyaterochka'
        result = await PyaterochkaScoped(engine.transport).search(req)
        observed.append(result.model_copy(deep=True))
        return result

    monkeypatch.setattr(engine,'_fetch_source',fetch)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    install_server_reads(app,engine,jobs)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as api:
            response = (await api.post('/api/search',json=request().model_dump(mode='json'))).raise_for_status().json()
            sid = response['search_id']
            prices = (await api.get(f'/api/search/{sid}/catalog-prices')).raise_for_status().json()['offers']
            progress = (await api.get('/api/catalog-progress?pyaterochka_store_id=T001')).raise_for_status().json()
        result, = observed
        if fault in {'branch','item_branch'}:
            assert not result.catalog_price_evidence
            assert not any(offer.store_context_verified for offer in result.offers)
            assert not any(offer['store_context_verified'] for offer in prices)
            with engine.price_history.connect() as db:
                assert db.execute('SELECT count(*) FROM prices').fetchone()[0] == 0
            assert not progress['x5_details']
            return
        assert len(result.offers) == 11 and all('Кефир' not in row.name for row in result.offers)
        assert len([url for url,_ in native.calls if '/products/' in url]) == 11
        with_extra = fault in {None,'variant','detail_branch','detail_sku'}
        expected = 12 if fault in {None,'variant'} else 11
        assert len(prices) == (12 if with_extra else 11)
        assert len(result.catalog_price_evidence) == int(with_extra)
        saved = progress['passes'][0]
        assert saved['unique_products_read'] == 13
        assert saved['sku_price_observations'] == {'with_saved_price_evidence':expected,'without_saved_price_evidence':13-expected}
        assert saved['total'] is None and not saved['full_assortment_verified']
        assert progress['x5_details'][0]['index_skus'] == 13
        with engine.price_history.connect() as db:
            assert db.execute('SELECT count(*) FROM prices').fetchone()[0] == expected
        if with_extra:
            extra, = result.catalog_price_evidence
            assert extra.id == native.off_query and extra.price_rub == 61
            assert extra.price_context_method == 'x5_selected_store_search'
            assert extra.stock is None and extra.availability == 'unknown'
            assert extra.nutrition.basis == 'unknown'
            with engine.price_history.connect() as db:
                row = db.execute('SELECT observed,price FROM prices WHERE identity=?',(price_key(extra),)).fetchone()
            assert row == (extra.observed_at,61)
            before = extra.model_dump_json()
            reopened = Engine(tmp_path)
            try:
                from tests.test_x5_detail_progress import progress as cold_progress
                again = await cold_progress(reopened)
                assert again['passes'][0]['sku_price_observations'] == saved['sku_price_observations']
                assert extra.model_dump_json() == before
            finally:
                await reopened.transport.close()
        if fault == 'variant':
            fallback = next(offer for offer in result.offers if offer.id == native.ids[0])
            page, = result.browser_evidence['pagination']
            assert fallback.price_rub == 50 and fallback.store_context_verified
            assert fallback.observed_at == page['x5_detail_anchors'][fallback.id]['listed_at']
            assert fallback.price_context_method == 'x5_selected_store_search'
            assert fallback.nutrition.basis == 'unknown'
            assert fallback.metrics['product_photo']['images'] == ['https://catalog-images.x5static.net/index.jpg']
            with engine.price_history.connect() as db:
                assert db.execute('SELECT observed,price FROM prices WHERE identity=?',(price_key(fallback),)).fetchall() == [(fallback.observed_at,50)]
        if fault in {'detail_branch','detail_sku'}:
            unverified = next(offer for offer in result.offers if offer.id == native.ids[0])
            assert not unverified.store_context_verified and unverified.price_context_method is None
            with engine.price_history.connect() as db:
                assert db.execute('SELECT count(*) FROM prices WHERE identity=?',(price_key(unverified),)).fetchone()[0] == 0
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
async def test_exact_x5_stock_survives_restart_without_a_price_or_product_match(tmp_path, monkeypatch):
    native = Stock()
    engine = Engine(tmp_path)
    engine.transport.x5_json = native.get
    observed = []

    async def fetch(source,req):
        assert source == 'pyaterochka'
        result = await PyaterochkaScoped(engine.transport).search(req)
        observed.append(result)
        return result

    monkeypatch.setattr(engine,'_fetch_source',fetch)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    install_server_reads(app,engine,jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as api:
            (await api.post('/api/search',json=request().model_dump(mode='json'))).raise_for_status()
        result, = observed
        page, = result.browser_evidence['pagination']
        store = page['store']
        saved = CatalogProgress(tmp_path).saved_pass('pyaterochka',store['id'],'direct',page['query'])
        known = saved['sku_card_observations']
        first, second = native.ids[:2]
        assert set(known) == {first,second,native.off_query,native.ids[-1]}
        assert known[first]['observed_at'] == page['x5_detail_anchors'][first]['listed_at']
        assert known[first]['stock_evidence'] == 'x5_store_search' and known[first]['catalog_quantity'] == 5
        assert known[second]['observed_at'] == page['x5_detail_observations'][second]['observed_at']
        assert known[second]['stock_evidence'] == 'x5_store_detail' and known[second]['reported_available'] is False
        assert 'catalog_quantity' not in known[second]
        assert known[native.off_query]['catalog_quantity'] == 0
        assert known[native.off_query]['published_availability'] == 'out_of_stock'
        assert known[native.ids[-1]]['reported_available'] is True and native.ids[-1] not in saved['sku_prices']
        assert len(saved['sku_prices']) == 12 and len(saved['ids']) == 13
        assert len([url for url,_ in native.calls if '/products/' in url])==11
    finally:
        await app.state.cursor_jobs.close()
        await app.state.shopping_refresh_jobs.close()
        await jobs.close()
        await engine.transport.close()

    reopened = Engine(tmp_path)
    fresh_app = FastAPI()
    fresh_jobs = SearchJobs(reopened.search)
    install(fresh_app,reopened,fresh_jobs)

    async def no_external_reads(*args,**kwargs):
        raise AssertionError('stock readback must not query the retailer')

    reopened.transport.x5_json = no_external_reads
    progress_path = '/api/catalog-progress?pyaterochka_store_id=T001'
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=fresh_app)) as api:
            progress = (await api.get(progress_path)).raise_for_status().json()
            reported, = progress['passes']
            assert reported['card_observations'] == {
                'checked_for_availability':4, 'seller_in_stock':2, 'seller_out_of_stock':2, 'seller_limited':0,
                'seller_unknown':9, 'nutrition_not_read':0, 'physical_stock_verified':False,
                'with_catalog_quantity':2, 'zero_catalog_quantity':1, 'with_availability_flag':4,
            }
            assert reported['freshness']['catalog_availability'] == {'available':2,'unavailable':2,'limited':0,'unknown':9}
            assert not reported['physical_shelf_verified'] and not reported['full_assortment_verified']
            assert reported['sku_price_observations']['with_saved_price_evidence']==12
            future = time.time() + 301
            monkeypatch.setattr('grocery.catalog_progress.time',SimpleNamespace(time=lambda:future))
            expired = (await api.get(progress_path)).raise_for_status().json()['passes'][0]
            assert expired['freshness']['stock']['stale']==4
            assert expired['freshness']['catalog_availability']['unknown']==13
            assert expired['freshness']['price']['fresh']==12
            assert expired['card_observations']==reported['card_observations']
    finally:
        await fresh_app.state.cursor_jobs.close()
        await fresh_app.state.shopping_refresh_jobs.close()
        await fresh_jobs.close()
        await reopened.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", [
    "listing_branch","detail_sku","detail_variant","detail_clock","detail_context","invalid_quantity",
])
async def test_x5_stock_rejects_mismatched_address_variant_and_time(tmp_path,violation):
    native = Stock()
    engine = Engine(tmp_path)
    engine.transport.x5_json = native.get
    try:
        result = await PyaterochkaScoped(engine.transport).search(request())
        page, = result.browser_evidence['pagination']
        first, second = native.ids[:2]
        stock = page['x5_stock_observations']
        if violation == 'listing_branch':
            stock[first]['search']['source_url'] = stock[first]['search']['source_url'].replace('/T001/','/T002/')
        elif violation == 'detail_sku':
            stock[second]['detail']['source_url'] = stock[second]['detail']['source_url'].replace(second,first)
        elif violation == 'detail_variant':
            stock[second]['detail']['identity'][2] = 300
        elif violation == 'detail_clock':
            stock[second]['detail']['observed_at'] = stock[second]['search']['observed_at']
        elif violation == 'detail_context':
            page['x5_detail_observations'][second]['state'] = 'context_unverified'
        else:
            stock[first]['search']['catalog_quantity'] = False
        clock = time.time()
        cards = x5_window_stock(page,x5_window_details(page,result,clock),clock)
        if violation in {'listing_branch','invalid_quantity'}:
            assert first not in cards and cards[second]['stock_evidence']=='x5_store_detail'
        elif violation == 'detail_context':
            assert second not in cards and cards[first]['stock_evidence']=='x5_store_search'
        else:
            assert cards[second]['stock_evidence']=='x5_store_search' and cards[second]['catalog_quantity']==5
    finally:
        await engine.transport.close()
