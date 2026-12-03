from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import asyncio

import httpx
import pytest
from fastapi import FastAPI

from grocery.engine import Engine
from grocery import list_workflow, perekrestok
from grocery.models import Nutrition, Offer, SearchRequest, Store
from grocery.perekrestok_labels import PerekrestokLabels
from grocery.selected_refresh import _refresh_batch


def offer():
    stamp=(datetime.now(timezone.utc)-timedelta(days=10)).isoformat()
    return Offer(id='410:4216657',catalog_product_id='4216657',source='perekrestok',
        name='Творог 5% Молочный знак, 180г',price_rub=51.99,amount=180,amount_unit='g',
        fulfillment='pickup',store_context_verified=True,availability='confirmed',
        store=Store(id='410',name='Перекрёсток',address='Москва, Тестовая улица, 1',
                    latitude=55.8084,longitude=37.7601),observed_at=stamp,stock_observed_at=stamp)


def publish(runtime, old, *, age_days=2):
    observed=(datetime.now(timezone.utc)-timedelta(days=age_days)).isoformat()
    attempt={'source':'perekrestok','sales_channel':'direct','status':'observed',
        'product_identity_verified':True,'variant_verified':True,'nutrition_verified':True,
        'selected_store_verified':True,'sku':old.catalog_product_id,'requested_sku':old.catalog_product_id,
        'title':old.name,'expected_name':old.name,'scope':'general_product_detail',
        'detail_branch_verified':False,'selected_store':old.store.model_dump(),'selected_sap_id':'TEST',
        'context_checked_at':datetime.now(timezone.utc).isoformat(),'observed_at':observed,
        'nutrition_observed_at':observed,'nutrition_basis':'100g',
        'source_url':perekrestok.API+'catalog/product/plu'+old.catalog_product_id,
        'nutrition':Nutrition(basis='100g',kcal=120,protein=16,fat=5,carbs=3).model_dump()}
    assert PerekrestokLabels(runtime).publish([attempt])==1
    return observed


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', [None,'context','variant'])
async def test_selected_refresh_applies_label_only_after_identity_checks(tmp_path,monkeypatch,changed):
    old=offer()
    label_stamp=publish(tmp_path,old)
    native_stamp=(datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat()
    new=old.model_copy(deep=True,update={'price_rub':59.99,'observed_at':native_stamp,
                                      'stock_observed_at':native_stamp})
    if changed=='context':
        new.store=new.store.model_copy(update={'id':'998'})
    elif changed=='variant':
        new.name='Творог 9% Молочный знак, 180г'

    class Reader:
        def __init__(self,transport):pass
        async def with_worker(self,operation):return await operation()
        async def read_saved(self,request,pairs,results):
            for index,_ in pairs:results[index]=(new,'unconfirmed')

    monkeypatch.setattr(perekrestok,'Perekrestok',Reader)
    calls=[]
    original=PerekrestokLabels.apply_offers
    def apply_offers(store,current):
        calls.append(current)
        return original(store,current)
    monkeypatch.setattr(PerekrestokLabels,'apply_offers',apply_offers)
    engine=SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path),search_lock=asyncio.Lock())
    result=await _refresh_batch(engine,[old],SearchRequest(query='творог'))
    row,=result['items']
    if changed:
        assert row['status']==('context_changed' if changed=='context' else 'identity_changed')
        assert row['current'] is None and calls==[]
        return
    current=row['current']
    assert row['status']=='refreshed' and len(calls)==1
    assert current['nutrition']['protein']==16
    assert current['metrics']['nutrition_observation']['observed_at']==label_stamp
    assert current['observed_at']==current['stock_observed_at']==native_stamp
    assert current['price_rub']==59.99 and current['availability']=='confirmed'
    assert current['cache_hit'] is False
    assert row['old']==old.model_dump() and old.nutrition.basis=='unknown'


@pytest.mark.asyncio
async def test_saved_list_and_detail_use_label_without_refreshing_prices_or_saving_choices(tmp_path,monkeypatch):
    engine=Engine(tmp_path)
    old=offer()
    label_stamp=publish(tmp_path,old)
    unlabelled=old.model_copy(deep=True,update={'id':'410:4216658','catalog_product_id':'4216658',
                                             'metrics':{'market':{'status':'saved-context'},'sentinel':{'old':1}}})
    saved={'id':'old','name':'Сохранённое','request':SearchRequest(query='творог').model_dump(),
        'items':[{'id':'one','offer':old.model_dump(),'quantity':1,'selected':False,'purchased':True},
                 {'id':'two','offer':unlabelled.model_dump(),'quantity':1,'selected':False,'purchased':True}]}
    engine.shopping.write('lists','old',saved)
    before=engine.shopping.read('lists','old')
    app=FastAPI()
    list_workflow.install(app,engine)

    async def conflicting_media(self,current):
        return {'nutrition':Nutrition(basis='100g',kcal=999,protein=1).model_dump(),'sections':[]}
    monkeypatch.setattr(list_workflow.Media,'detail',conflicting_media)
    try:
        async with httpx.AsyncClient(base_url='http://local',transport=httpx.ASGITransport(app=app)) as client:
            response=await client.get('/api/lists/old')
            assert response.status_code==200
            row,unchanged=response.json()['items']
            assert unchanged['offer']==unlabelled.model_dump()
            assert row['offer']['nutrition']['protein']==16
            summary=row['nutrition_summary']
            assert summary['package_kcal']==216 and summary['fiber_status']=='unknown'
            assert summary['observation']=={'scope':'general_product_detail','observed_at':label_stamp,
                'source_url':perekrestok.API+'catalog/product/plu4216657','cache_hit':True}
            assert row['offer']['observed_at']==row['offer']['stock_observed_at']==old.observed_at
            assert row['offer']['price_rub']==old.price_rub and row['price_fresh'] is False
            assert row['selected'] is False and row['purchased'] is True

            detail=await client.get('/api/lists/old/items/one/detail')
            assert detail.status_code==200
            data=detail.json()
            assert data['product']['nutrition']['kcal']==120
            assert data['nutrition']['observation']['observed_at']==label_stamp
            assert data['product']['observed_at']==old.observed_at
        assert engine.shopping.read('lists','old')==before
    finally:
        await engine.transport.close()


def test_list_resolver_ignores_expired_labels_and_keeps_other_networks(tmp_path):
    old=offer()
    publish(tmp_path,old,age_days=31)
    other=old.model_copy(deep=True,update={'source':'magnit','nutrition':Nutrition(basis='100g',protein=9)})
    engine=SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path))
    resolved=list_workflow.resolve_saved_offers(engine,[old.model_dump(),other.model_dump()])
    assert resolved[0].model_dump()==old.model_dump()
    assert resolved[1].model_dump()==other.model_dump()
    assert 'observation' not in list_workflow.nutrition_summary(resolved[1])


def test_legacy_invalid_label_provenance_does_not_break_media_resolution():
    old=offer().model_copy(update={'nutrition':Nutrition(basis='100g',protein=9),
                                 'metrics':{'nutrition_observation':'legacy-invalid-value'}})
    resolved=list_workflow.verified_nutrition(old,{'nutrition':Nutrition(basis='100g',protein=16).model_dump()})
    assert resolved.nutrition.protein==16
