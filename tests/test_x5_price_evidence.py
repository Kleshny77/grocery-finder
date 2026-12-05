"""Addressed X5 prices survive display relevance without extra native reads."""
import ast
from copy import deepcopy
from pathlib import Path
import sqlite3

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from grocery.engine import Engine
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
