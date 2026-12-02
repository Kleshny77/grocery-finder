import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from grocery.coverage_journal import CoverageJournal
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.market import identity
from grocery.models import DealsRequest, Location, Nutrition, Offer, SearchRequest, SourceResult, Store, now
from grocery.price_history import PriceHistory
from grocery.ranking import rank
from grocery.deals import collect
from grocery.walking import walk, WalkRequest


def offer(source='magnit', price=80, **kw):
    return Offer(**(dict(id='sku', source=source, name='Напиток Evervess Cola ваниль 500мл',
        price_rub=price, amount=500, amount_unit='ml', fulfillment='pickup', store_context_verified=True,
        store=Store(id=source+'1', name=source, address='Москва, Амурская, 2',
                    latitude=55.809, longitude=37.76, distance_m=100)) | kw))


def test_reference_price_and_legacy_journal_do_not_count(tmp_path):
    (tmp_path/'coverage-observations.json').write_text(json.dumps({'version': 1, 'networks': {},
        'branches': {'magnit:old': {'last_attempt': {'state': 'offers'},
                                  'last_price_example': {'price_rub': 100}}}}))
    j = CoverageJournal(tmp_path)
    assert 'last_price_example' not in j.data['branches']['magnit:old']
    ref = offer(price_is_reference_only=True)
    j.record(SearchRequest(query='кола'), SourceResult(source='magnit', status='ok', offers=[ref],
        stores=[ref.store], browser_evidence={'branches':[{'store_id':ref.store.id, 'state':'offers'}]}))
    assert 'last_price_example' not in j.data['branches']['magnit:magnit1']
    assert j.data['branches']['magnit:magnit1']['last_attempt']['state'] == 'prices_hidden'


@pytest.mark.asyncio
async def test_identical_concurrent_jobs_merge_but_new_refresh_does_not():
    event = asyncio.Event(); calls=[]
    async def search(req):
        calls.append(req)
        await event.wait()
        return {'query':req.query}
    jobs=SearchJobs(search)
    try:
        req=SearchRequest(query='кола', sources=['magnit','pyaterochka'])
        a=await jobs.start(req,wait_seconds=0)
        b=await jobs.start(req.model_copy(update={'sources':['pyaterochka','magnit']}),wait_seconds=0)
        assert a['job_id']==b['job_id']
        c=await jobs.start(req.model_copy(update={'quantity':2}),wait_seconds=0)
        assert c['job_id']!=a['job_id']
        event.set();await jobs.poll(a['job_id'],wait_seconds=.1);await jobs.poll(c['job_id'],wait_seconds=.1)
        await jobs.start(req,wait_seconds=.1)
        assert len(calls)==3
    finally: await jobs.close()


def test_market_prices_match_exact_named_pack_not_flavour_weight_or_stale():
    ordinary=offer('pyaterochka',60, regular_price_rub=None)
    sale=offer('magnit',80,regular_price_rub=200)
    variants=[offer('dixy',10,name='Напиток Evervess Cola вишня 500мл'),
        offer('lenta',20,amount=1000,name='Напиток Evervess Cola ваниль 1л'),
        offer('spar',15,observed_at=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat())]
    result=rank([sale,ordinary,*variants],SearchRequest(query='кола',mode='price'))
    a=next(o for o in result['groups']['nearby_catalog'] if o.source=='magnit')
    assert a.metrics['market']['other_chain_min_rub']==60
    assert a.metrics['market']['saving_vs_other_chain_rub']==-20
    assert len(result['market_comparisons'])==1
    assert identity(offer(name='Молоко стерилизованное 3.2% 500мл')) is None
    assert identity(offer(name='Напиток Добрый Cola без сахара 500мл')) != identity(offer(name='Напиток Добрый Cola с сахаром 500мл'))


def test_edible_mass_and_package_calories_require_explicit_compatible_basis():
    req=SearchRequest(query='тунец')
    tuna=offer(name='Тунец с заливкой 200г',amount=200,amount_unit='g',
        nutrition=Nutrition(basis='100g',protein=20,kcal=100))
    a=rank([tuna],req)['groups']['nearby_catalog'][0]
    assert a.metrics['rub_per_25g_protein'] is None and a.metrics['package_kcal'] is None
    tuna.edible_amount_g=100;tuna.edible_amount_evidence='Масса рыбы без заливки 100г'
    tuna.nutrition.mass_scope='edible'
    a=rank([tuna],req)['groups']['nearby_catalog'][0]
    assert a.metrics['edible_unit_price_rub_kg']==800
    assert a.metrics['rub_per_25g_protein']==100
    assert a.metrics['package_kcal']==100


def test_history_requires_different_days_and_keeps_terms(tmp_path):
    history=PriceHistory(tmp_path);req=SearchRequest(query='кола');o=offer()
    for day, price in [(3,100),(2,110),(1,90)]:
        prior=o.model_copy(update={'price_rub':price, 'observed_at':(datetime.now(timezone.utc)-timedelta(days=day)).isoformat()})
        result=SourceResult(source='magnit',status='ok',offers=[prior])
        history.record(req,result);history.record(req,result)
    s=history.summarize(o)
    assert s['observed_days']==3 and s['median_daily_price_rub']==100
    assert s['saving_vs_history_percent']==20 and len(s['observations'])==3
    assert history.summarize(o.model_copy(update={'requires_loyalty':True}))['status']=='insufficient_history'


@pytest.mark.asyncio
async def test_batch_includes_ordinary_competitor_and_category_diversity(tmp_path):
    engine=Engine(tmp_path)
    calls=[]
    async def read(source,req):
        calls.append((source,req.query))
        product = offer(source,60 if source=='pyaterochka' else 80,
            name='Шоколад Ritter Sport молочный 100г' if req.query=='шоколад' else 'Творог Простоквашино 5% 200г',
            amount=100 if req.query=='шоколад' else 200,amount_unit='g',regular_price_rub=200 if source=='magnit' else None)
        return SourceResult(source=source,status='ok',offers=[product],stores=[product.store])
    engine.run_source=read
    try:
        response=await collect(engine,DealsRequest(queries=['шоколад','творог'],sources=['magnit','pyaterochka']))
        assert len(calls)==4
        assert len(response['deals'])==2
        assert {r['category'] for r in response['deals']}=={'Сладкое','Молочные продукты'}
        assert all(r['source']=='pyaterochka' for r in response['deals'])
        assert all(r['metrics']['market']['saving_vs_other_chain_rub']==20 for r in response['deals'])
        current=engine.get_search_result(response['search_id'])
        assert len(current['deals'])==2
        assert len(current['category_attempts'])==4
    finally: await engine.transport.close()


@pytest.mark.asyncio
async def test_batch_latest_price_replaces_earlier_cheaper_observation(tmp_path):
    engine=Engine(tmp_path);calls=[]
    async def read(source,req):
        calls.append(req.query)
        o=offer(price=40 if len(calls)==1 else 70)
        return SourceResult(source=source,status='ok',offers=[o])
    engine.run_source=read
    try:
        result=await collect(engine,DealsRequest(queries=['Evervess','кола'],sources=['magnit']))
        assert len(result['deals'])==1
        assert result['deals'][0]['price_rub']==70
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_walk_uses_roads_all_stops_and_does_not_fake_unavailable_route(tmp_path):
    engine=Engine(tmp_path);o=offer()
    sid=engine._save_snapshot(SearchRequest(query='кола'),[SourceResult(source='magnit',status='ok',offers=[o])])
    request=WalkRequest(items=[{'source':'magnit','offer_id':'sku','store_id':'magnit1'}],max_distance_m=300)
    def route(req):
        if '/table/' in str(req.url): return httpx.Response(200,json={'code':'Ok','distances':[[0,200],[210,0]]})
        return httpx.Response(200,json={'code':'Ok','routes':[{'distance':410,'duration':300,'geometry':{}}]})
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
            r=await walk(engine,sid,request,client)
            assert r['status']=='over_budget' and r['distance_m']==410
            assert r['distance_kind']=='walking' and len(r['stops'])==1
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(503))) as client:
            r=await walk(engine,sid,request,client)
            assert r['status']=='routing_unavailable' and r['distance_m'] is None
    finally: await engine.transport.close()


@pytest.mark.asyncio
async def test_restart_history_is_not_live_and_excluded_exports_stay_excluded(tmp_path):
    engine=Engine(tmp_path);req=SearchRequest(query='кола')
    engine.coverage_journal.record(req,SourceResult(source='magnit',status='ok',offers=[offer()]))
    restarted=Engine(tmp_path)
    try:
        row=next(s for s in restarted.sources() if s['id']=='magnit')
        assert row['status']=='not_checked'
        assert row['historical_check']['status']=='ok'
        assert not row['history_is_current_verification']
        sid=restarted._save_snapshot(req,[SourceResult(source='lavka',status='ok',offers=[offer('lavka')])])
        assert restarted.get_search_catalog_prices(sid)['offers']==[]
    finally:
        await engine.transport.close();await restarted.transport.close()


def test_review_rating_is_only_from_exact_version_and_preserves_unknown_dates():
    from grocery.product_review import parse_review
    o=offer()
    product={'@type':'Product','name':o.name,'aggregateRating':{'ratingValue':4.8,'reviewCount':32}}
    page='<script type="application/ld+json">'+json.dumps(product)+'</script>'
    result=parse_review(page,o)
    assert result['rating']==4.8 and result['review_count']==32
    assert result['published_review_dates']==[]
    other=offer(name=o.name.replace('ваниль','вишня'))
    assert parse_review(page,other)['status']=='variant_not_verified'
    product['review']=[{'reviewBody':'Свежий вкус, нравится ваниль.', 'datePublished':'2026-11-10',
                        'reviewRating':{'ratingValue':5}}]
    result=parse_review('<script type="application/ld+json">'+json.dumps(product)+'</script>',o)
    assert result['status']=='reviews_observed' and result['returned_review_count']==1
    assert result['reviews'][0]['published_at']=='2026-11-10'


def test_any_valid_store_code_and_zones_are_supported():
    from grocery.zones import location_for
    from pydantic import ValidationError
    assert SearchRequest(query='кола',pyaterochka_store='37IB').pyaterochka_store=='37IB'
    with pytest.raises(ValidationError):SearchRequest(query='кола',pyaterochka_store='../secret')
    assert location_for('home').radius_m==3000
    assert location_for('pokra').radius_m==2000
    assert location_for('pokra',1500).radius_m==1500


@pytest.mark.asyncio
async def test_failed_job_diagnostics_contain_no_exception_secrets(tmp_path):
    async def fail(req):raise RuntimeError('Cookie: secret-private-value')
    path=tmp_path/'diagnostics.json';jobs=SearchJobs(fail,diagnostics_path=path)
    try:
        result=await jobs.start(SearchRequest(query='кола'))
        data=json.loads(path.read_text())
        assert data[0]['diagnostic_id']==result['diagnostic_id']
        assert data[0]['error_code']=='internal' and 'secret' not in path.read_text()
        assert path.stat().st_mode & 0o777 == 0o600
    finally:await jobs.close()


@pytest.mark.asyncio
async def test_progress_contains_completed_source_and_pending_without_new_fetch(tmp_path):
    engine=Engine(tmp_path);event=asyncio.Event();calls=[]
    class Catalog:
        background_http=True
        def __init__(self,source): self.source=source
        async def search(self,req):
            calls.append(self.source)
            if self.source=='magnit':await event.wait()
            o=offer(self.source)
            return SourceResult(source=self.source,status='ok',offers=[o])
    engine.providers={'magnit':Catalog('magnit'),'pyaterochka':Catalog('pyaterochka')}
    jobs=SearchJobs(engine.search)
    try:
        a=await jobs.start(SearchRequest(query='кола',sources=['magnit','pyaterochka']),wait_seconds=.02)
        assert a['progress']['pending']==['magnit']
        assert a['progress']['completed'][0]['source']=='pyaterochka'
        assert a['progress']['partial']['matched_offers']==1
        await jobs.poll(a['job_id'],wait_seconds=0)
        assert len(calls)==2
        event.set();await jobs.poll(a['job_id'],wait_seconds=.1)
    finally:
        await jobs.close();await engine.transport.close()


@pytest.mark.asyncio
async def test_deals_reserve_requests_for_second_chain(tmp_path):
    from grocery.budget import Budget, BudgetExceeded, consume, current_budget
    engine = Engine(tmp_path)
    parent = Budget(6)
    token = current_budget.set(parent)
    async def read(source, req):
        for _ in range(6 if source == 'magnit' else 1):
            try:
                consume()
            except BudgetExceeded:
                break
        return SourceResult(source=source, status='partial', offers=[offer(source)])
    engine.run_source = read
    try:
        data = await collect(engine, DealsRequest(queries=['шоколад'], sources=['magnit', 'lenta']))
        attempts = data['category_attempts']
        assert [a['requests_used'] for a in attempts] == [3, 1]
        assert attempts[0]['limited'] and parent.used == 4
    finally:
        current_budget.reset(token)
        await engine.transport.close()


def test_concurrent_chains_can_spend_unused_requests_but_keep_siblings_share():
    from grocery.budget import Budget, BudgetExceeded
    root = Budget(12)
    first, second, last = root.reserve(3)
    for _ in range(8):
        first.consume()
    with pytest.raises(BudgetExceeded):
        first.consume()
    assert not root.exhausted and root.used == 8
    second.release()
    first.consume()
    first.release()
    for _ in range(3):
        last.consume()
    with pytest.raises(BudgetExceeded):
        last.consume()
    last.release()
    assert root.used == 12 and root.reserved == 0
