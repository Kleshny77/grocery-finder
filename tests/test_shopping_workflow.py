from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from copy import deepcopy
import asyncio
import httpx
import pytest
from grocery.models import Offer,Store,SearchRequest,SourceResult,QuantityPromotion,Nutrition
from grocery.engine import Engine
from grocery.market import identity
from grocery.shopping import *
from grocery.selected_refresh import same_variant,context_equal
from grocery.alternatives import AlternativeRequest,find
from grocery.budget import Budget,BudgetClient,current_budget,BudgetExceeded
from grocery.jobs import SearchJobs


def item(source='magnit',code='a',price=70,size=500,name=None):
    return Offer(id='cola',source=source,catalog_product_id='cola',name=name or f'Напиток Evervess кола без сахара {size}мл',
        price_rub=price,amount=size,amount_unit='ml',fulfillment='pickup',store_context_verified=True,
        store=Store(id=code,name=source,address='Москва, тест '+code,latitude=55.808,longitude=37.76+len(code)*.001,distance_m=100))


def snapshot(engine,rows,**kw):
    request=SearchRequest(query='кола',sources=list(dict.fromkeys(o.source for o in rows)),**kw)
    sid=engine._save_snapshot(request,[SourceResult(source=s,status='ok',offers=[o for o in rows if o.source==s]) for s in request.sources])
    return sid,engine._get_snapshot(sid)


def ref(o):return Reference(source=o.source,offer_id=o.id,store_id=o.store.id,sales_channel=o.sales_channel)


def test_aliases_change_brand_and_tokens_but_keep_flavour_negation_and_size():
    a=item(name='Йогурт Teos греческий 2% 140г');b=a.model_copy(update={'name':'Йогурт Теос греческий 2% 140г','brand':'Теос'})
    assert identity(a)==identity(b)
    assert identity(a)!=identity(b.model_copy(update={'name':'Йогурт Теос греческий 5% 140г'}))
    assert identity(item())!=identity(item(name='Напиток Evervess кола с сахаром 500мл'))
    assert identity(item())!=identity(item(size=1000))
    assert identity(item(),ignore_size=True)==identity(item(size=1000),ignore_size=True)


@pytest.mark.asyncio
async def test_pack_cost_rounds_up_and_applies_terms_without_mutating_snapshot(tmp_path):
    engine=Engine(tmp_path);a=item(price=40);b=item('pyaterochka',price=140,size=2000)
    a.quantity_promotion=QuantityPromotion(price_rub=30,minimum_quantity=3,condition='от 3 шт')
    sid,s=snapshot(engine,[a,b]);need=Need(reference=ref(a),amount=2000,unit='ml')
    try:
        r=quantity_comparison(engine,sid,need)
        assert r['options'][0]['total_rub']==120 and r['options'][0]['packages']==4
        assert r['options'][1]['total_rub']==140
        assert a.price_rub==40 and s.results[0].offers[0].price_rub==40
        n=Need(reference=ref(a),amount=600,unit='ml')
        assert package_cost(a,n,s.request)['total_rub']==80
        a.quantity_promotion.requires_loyalty=True
        assert package_cost(a,need,s.request)['total_rub']==160
        assert package_cost(a,need.model_copy(update={'unit':'g'}),s.request) is None
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_lists_survive_restart_preserve_old_time_and_require_refresh(tmp_path):
    engine=Engine(tmp_path);o=item();sid,s=snapshot(engine,[o])
    saved=engine.shopping.save_list(engine,SaveList(search_id=sid,items=[Selection(**ref(o).model_dump(),quantity=3)]))
    assert len(saved['id'])==32
    prior=saved['items'][0]['offer']['observed_at']
    try:
        engine.search_snapshots.clear()
        other=ShoppingState(tmp_path);view=other.list_view(saved['id'])
        assert view['items'][0]['quantity']==3 and view['items'][0]['offer']['observed_at']==prior
        old=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
        saved['items'][0]['offer']['observed_at']=old;other.write('lists',saved['id'],saved)
        assert other.list_view(saved['id'])['items'][0]['needs_refresh']
        assert other.delete('lists',saved['id'])['deleted']
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_ambiguous_branch_reference_rejected_and_tastes_reversible(tmp_path):
    engine=Engine(tmp_path);a=item();b=item(code='b');sid,s=snapshot(engine,[a,b])
    try:
        with pytest.raises(ValueError):resolve(s,Reference(source='magnit',offer_id='cola'))
        p=engine.shopping.save_taste(engine,TasteRequest(search_id=sid,reference=ref(a),verdict='avoid'))
        assert engine.shopping.preference(a,'daily')['verdict']=='avoid'
        assert engine.shopping.preference(a,'gifts') is None
        response=engine._comparison(s.request,s.results,sid)
        assert response['personal_exclusions'] and response['matched_offers']==2
        assert not response['winners']['price']
        engine.shopping.delete('tastes',p['id']);assert engine.shopping.preference(a,'daily') is None
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_basket_all_needs_route_and_pinned_store(tmp_path):
    engine=Engine(tmp_path)
    cola_a=item('magnit','a',40);cola_b=item('pyaterochka','bb',70)
    yogurt_a=item('magnit','a',120,name='Йогурт Teos греческий 140г');yogurt_a.id='yogurt';yogurt_a.amount=140;yogurt_a.amount_unit='g'
    yogurt_b=yogurt_a.model_copy(deep=True);yogurt_b.source='pyaterochka';yogurt_b.store=cola_b.store;yogurt_b.price_rub=50
    sid,s=snapshot(engine,[cola_a,cola_b,yogurt_a,yogurt_b]);s.request.match_queries=['кола','йогурт']
    req=BasketRequest(needs=[Need(reference=ref(cola_a),amount=1,unit='package',fixed_store=True),Need(reference=ref(yogurt_a),amount=1,unit='package')],max_distance_m=1000)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'code':'Ok','distances':[[0,100,200],[100,0,100],[200,100,0]]}))) as client:
        result=await optimize(engine,sid,req,client)
        assert result['status']=='ok'
        assert result['plans'][0]['total_rub']==90 and result['plans'][0]['store_count']==2
        assert result['plans'][0]['saving_vs_one_store_rub']==70
        assert len(result['plans'][0]['purchases'])==2 and result['plans'][0]['distance_m']==400
    await engine.transport.close()


@pytest.mark.asyncio
async def test_alternatives_require_explicit_claims_and_nutrition_basis(tmp_path):
    engine=Engine(tmp_path);a=item(price=90);b=item('pyaterochka',price=60,name='Напиток Добрый кола без сахара 500мл')
    b.nutrition=Nutrition(basis='100ml',kcal=1);c=item('dixy',price=20,name='Напиток Добрый кола 500мл')
    duplicate=b.model_copy(deep=True);duplicate.store=item(code='other').store;duplicate.price_rub=70
    sid,_=snapshot(engine,[a,b,c,duplicate])
    try:
        result=find(engine,sid,AlternativeRequest(reference=ref(a),category_query='кола',must_include=['без сахара'],max_kcal=2))
        assert len(result['alternatives'])==1 and result['alternatives'][0]['offer']['source']=='pyaterochka'
        assert result['alternatives'][0]['kind']=='substitute'
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_request_budget_stops_before_network_call():
    calls=[];budget=Budget(2);token=current_budget.set(budget)
    try:
        async with BudgetClient(transport=httpx.MockTransport(lambda r:(calls.append(r),httpx.Response(200))[1])) as client:
            await client.get('https://example.com/1');await client.get('https://example.com/2')
            with pytest.raises(BudgetExceeded):await client.get('https://example.com/3')
        assert len(calls)==2 and budget.used==2 and budget.exhausted
    finally:current_budget.reset(token)


@pytest.mark.asyncio
async def test_cancel_shared_job_keeps_completed_sources_and_does_not_cancel_other(tmp_path):
    engine=Engine(tmp_path);waiting=asyncio.Event()
    async def read(source,req):
        if source=='pyaterochka':waiting.set();await asyncio.sleep(60)
        return SourceResult(source=source,status='ok',offers=[item(source)])
    engine.run_source=read;jobs=SearchJobs(engine.search)
    try:
        req=SearchRequest(query='кола',sources=['magnit','pyaterochka'])
        a=await jobs.start(req,wait_seconds=0);b=await jobs.start(req,wait_seconds=0)
        await waiting.wait();result=await jobs.cancel(a['job_id'])
        assert a['job_id']==b['job_id'] and result['stop_reason']=='user_cancelled'
        assert result['search_id'] and result['matched_offers']==1
        assert engine._get_snapshot(result['search_id']).results[0].offers
    finally:await jobs.close();await engine.transport.close()
