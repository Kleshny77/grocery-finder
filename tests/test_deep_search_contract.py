from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_generations import CatalogGenerations
from grocery.catalog_progress import CatalogProgress
from grocery import coverage as coverage_module
from grocery.deep_catalog import CatalogSnapshots
from grocery.magnit_scan import SORT, enrich_snapshot
from grocery.models import Offer, QuantityPromotion, SearchRequest, SourceResult, Store, now
from grocery.promotion_scan import PromotionScanRequest, install as install_scans
from grocery.providers import Magnit
from grocery.ranking import rank, relevance
from grocery.shopping import Need, Reference, package_cost
from grocery.shopping_api import install as install_shopping
from tests.test_coverage import make_engine, registry_item
from tests.test_providers import MagnitTransport

CLOCK = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
STORE = Store(id='500', name='Магнит', address='Москва, ул Тестовая, д 2',
              latitude=55.75, longitude=37.62, distance_m=10)


def local_offer(id, name, **updates):
    return Offer(**(dict(id=id, name=name, source='magnit', store=STORE, store_context_verified=True,
                        price_rub=100, fulfillment='pickup', sales_channel='magnit_in_store') | updates))


@pytest.mark.parametrize('query', ['батат', 'батата', 'бататы', 'сладкий картофель', 'сладкого картофеля'])
def test_sweet_potato_aliases_never_rank_other_vegetables(query):
    products = [local_offer('1000', 'Батат белый'), local_offer('1001', 'Сладкий картофель'),
                local_offer('1', 'Тыква Баттернат', price_rub=30), local_offer('2', 'Картофель молодой'),
                local_offer('3', 'Чипсы из батата')]
    result = rank(products, SearchRequest(query=query))
    assert {o.id for o in result['groups']['nearby_catalog']} == {'1000', '1001'}
    assert {o['id'] for o in result['substitutions']} == {'1', '2'}
    assert not rank(products, SearchRequest(query=query, min_protein=2))['substitutions']


@pytest.mark.parametrize('query', ['пшено', 'пшена', 'пшённая крупа', 'крупа пшенная'])
def test_millet_query_does_not_rank_wheat_or_semolina(query):
    products = [local_offer('1000', 'Пшено шлифованное 400 г'), local_offer('1001', 'Крупа пшённая 800 г'),
                local_offer('1002', 'Крупа пшеничная 5 пакетов по 80 г'),
                local_offer('1003', 'Манка из твёрдой пшеницы 500 г'),
                local_offer('1004', 'Пшённая мука 500 г')]
    result = rank(products, SearchRequest(query=query))
    assert {offer.id for offer in result['groups']['nearby_catalog']} == {'1000', '1001'}


def test_identifier_matches_exact_native_values_and_only_verified_barcodes():
    o = local_offer('store:1000', 'Батат', catalog_product_id='1000',
                    gtin='4600000000001', gtin_verified=True)
    for query in ('артикул 1000', 'SKU #1000', '1000', 'штрихкод 4600000000001', '4600000000001'):
        assert relevance(o, SearchRequest(query=query))
    for query in ('100', 'штрихкод 1000', 'артикул 4600000000001', 'хз'):
        assert not relevance(o, SearchRequest(query=query))
    assert not relevance(o.model_copy(update={'gtin_verified':False}), SearchRequest(query='штрихкод 4600000000001'))


@pytest.mark.asyncio
async def test_magnit_alias_fallback_and_exact_article_use_scoped_catalog_paths():
    class Reader(MagnitTransport):
        async def json(self, url, **kwargs):
            result = await super().json(url, **kwargs)
            if url.endswith('/goods/search'):
                term = kwargs['json']['term']
                result['items'][0]['name'] = 'Тыква Баттернат' if term == 'батат' else 'Сладкий картофель'
                result['items'][0]['productId'] = '1001' if term == 'батат' else '1002'
            return result
    transport = Reader()
    request = SearchRequest(query='батата')
    response = await Magnit(transport).search(request)
    assert [row['term'] for row in transport.search_requests] == ['батат', 'батат', 'сладкий картофель']
    result = rank(response.offers, request)
    assert [o.id for o in result['groups']['nearby_catalog']] == ['1002']
    assert [o['id'] for o in result['substitutions']] == ['1001']

    transport = MagnitTransport()
    transport.detail_overrides = {'name':'Батат', 'weighted':{'isWeighted':True, 'unitLabel':'1 кг', 'unitPrice':35999}}
    request = SearchRequest(query='артикул 1000225742')
    response = await Magnit(transport).search(request)
    assert not transport.search_requests and len(transport.detail_requests) == 1
    assert response.offers[0].id == '1000225742' and response.offers[0].store_context_verified
    assert rank(response.offers, request)['winners']['price']['kg'].price_rub == pytest.approx(359.99)
    transport.detail_overrides['catalogType'] = '3'
    other_channel = await Magnit(transport).search(request)
    assert not other_channel.offers
    assert other_channel.browser_evidence['branches'][0]['state'] == 'context_mismatch'


def add_snapshot(runtime, stamp):
    snapshots = CatalogSnapshots(CatalogProgress(runtime).path)
    store = STORE.model_dump()
    sid = snapshots.start('magnit', store, 'magnit_in_store', SORT, 3, revision='example')
    offer = local_offer('1000', 'Батат', observed_at=stamp, stock=5,
                        price_basis='kg', stock_observed_at=stamp)
    expired_at = (datetime.fromisoformat(stamp) + timedelta(minutes=2)).isoformat()
    second = local_offer('1002', 'Сладкий картофель', observed_at=stamp, price_basis='kg',
                         price_valid_until=expired_at)
    snapshots.record(sid, store=store, channel='magnit_in_store', offset=0, total=3, next_offset=None,
                     observed_at=stamp, source_revision='example', rows=[
        {'sku':'1000', 'name':'Батат', 'price_state':'priced', 'offer':offer.model_dump(),
         'availability':'available', 'stock_observed_at':stamp},
        {'sku':'1001', 'name':'Рис', 'price_state':'price_missing', 'offer':None, 'availability':'unavailable'},
        {'sku':'1002', 'name':'Сладкий картофель', 'price_state':'priced', 'offer':second.model_dump()},
    ])
    return snapshots, sid


def test_catalog_depth_stays_fixed_when_prices_and_stock_age_separately(tmp_path):
    snapshots, sid = add_snapshot(tmp_path, CLOCK.isoformat())
    initial = snapshots.manifest(sid, clock=CLOCK)
    later = CLOCK + timedelta(minutes=6)
    aged = snapshots.manifest(sid, clock=later)
    assert aged['unique_skus'] == initial['unique_skus'] == 3
    assert aged['published_catalog_complete'] and aged['price_states'] == initial['price_states']
    assert aged['freshness']['price'] == {'fresh':1, 'stale':0, 'expired':1, 'unknown':1}
    assert aged['freshness']['stock'] == {'fresh':0, 'stale':2, 'expired':0, 'unknown':1}
    trace = snapshots.trace(sid, '1000', 'сладкий картофель', clock=later, price_max_age_seconds=300,
                            stock_max_age_seconds=600)
    assert trace['state'] == 'price_stale' and trace['freshness']['stock']['availability'] == 'available'
    assert trace['observed_at'] == CLOCK.isoformat()
    assert snapshots.trace(sid, '1002', clock=later)['state'] == 'price_expired'
    assert snapshots.trace(sid, '9999', clock=later)['freshness']['stock']['availability'] == 'unknown'
    assert snapshots.manifest(sid, clock=CLOCK)['freshness'] == initial['freshness']


@pytest.mark.asyncio
async def test_snapshot_api_exposes_age_limits_and_keeps_unknown_skus_out_of_stock_inference(tmp_path):
    snapshots, sid = add_snapshot(tmp_path, now())
    app = FastAPI()
    jobs = install_scans(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get(f'/api/catalog-snapshots/{sid}', params={
                'sku':'999', 'stock_max_age_seconds':29, 'price_max_age_seconds':86400})
            assert response.status_code == 200
            assert response.json()['freshness']['stock_max_age_seconds'] == 29
            assert response.json()['state'] == 'not_observed_in_snapshot'
            assert (await client.get(f'/api/catalog-snapshots/{sid}', params={'stock_max_age_seconds':0})).status_code == 422
    finally:
        await jobs.close()


@pytest.mark.asyncio
async def test_magnit_card_jobs_enrich_categories_and_label_without_rewriting_snapshot(tmp_path, monkeypatch):
    import asyncio

    snapshots, sid = add_snapshot(tmp_path, CLOCK.isoformat())
    generations = CatalogGenerations(snapshots)
    decision = generations.finish_snapshot(sid)
    initial_page = snapshots.page(sid,0)
    calls = []
    retrying = False
    confirming = False

    async def directory(self, request):
        return [{'externalId':{'storeCode':STORE.id},'storeTypeV2':'MM','address':STORE.address,
                 'coordinates':{'latitude':STORE.latitude,'longitude':STORE.longitude}}], False

    label = {'type':'nutritionFactsType','name':'Пищевая ценность в 100 граммах','parameters':[
        {'name':'Ккал','value':'86'}, {'name':'Белки','value':'1.6'},
        {'name':'Жиры','value':0}, {'name':'Углеводы','value':'20.2'}]}

    async def native(url, *, params):
        assert params == {'storetype':'1','catalogtype':'1'}
        sku = url.split('/')[-3]
        calls.append(sku)
        names = {'1000':'Батат','1001':'Рис','1002':'Сладкий картофель с другой фасовкой 250 г'}
        catalog_type = '3' if sku == '1001' and not retrying else '1'
        categories = [99] if retrying and not confirming else [10,20,10,True,0]
        observed_label = label if retrying else {**label,'parameters':label['parameters'][:-1]}
        return {'id':sku,'name':names[sku],'storeCode':STORE.id,
                'pageUrl':f'https://magnit.ru/product/{sku}?shopCode={STORE.id}&shopType=1&catalogType={catalog_type}',
                'categories':categories, 'details':[observed_label], 'price':1,
                'isMissing':True}

    monkeypatch.setattr(Magnit,'store_payload',directory)
    engine = SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path,json=native),search_lock=asyncio.Lock())
    app = FastAPI()
    jobs = install_scans(app,engine)
    request = {'source':'magnit','store_ids':[STORE.id],'record_snapshot':True,'snapshot_id':sid,
        'snapshot_detail_limit':2,
        'location':{'latitude':STORE.latitude,'longitude':STORE.longitude,'radius_m':100}}

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            async def submit(body):
                response = await client.post('/api/promotion-scan-jobs/start',json=body)
                assert response.status_code == 200
                value = response.json()
                while value['status'] == 'running':
                    value = (await client.get('/api/promotion-scan-jobs/'+value['job_id'])).json()
                assert value['stop_reason'] is None
                return value

            await submit(request)
            await submit(request)
            response = await client.get(f'/api/catalog-snapshots/{sid}')
            manifest = response.json()
            assert manifest['detail_observations'] == {
                'attempted_skus':3,'unresolved_assortment_skus':0,'verified_cards':1,'category_observed_skus':1,
                'category_missing_after_enrichment_skus':2,'overlapping_category_memberships':1,
                'nutrition_observed_skus':1,'full_kbju_skus':0,
                'unresolved_conflict_skus':1,'unresolved_category_conflict_skus':0,
                'unresolved_nutrition_conflict_skus':0,'unresolved_identity_conflict_skus':1,
                'full_kbju_without_conflicts_skus':0,
            }
            assert manifest['detail_categories'] == [
                {'category':'10','expected':None,'observed_unique_skus':1},
                {'category':'20','expected':None,'observed_unique_skus':1},
            ]
            assert manifest['categories'] == [] and manifest['overlapping_category_memberships'] == 0
            assert manifest['missing_category_count'] == 3 and not manifest['category_tree_observed']
            assert manifest['nutrition_observed_skus'] == 0
            assert manifest['snapshot_decision'] == decision
            good = (await client.get(f'/api/catalog-snapshots/{sid}',params={'sku':'1000'})).json()
            rejected_mode = (await client.get(f'/api/catalog-snapshots/{sid}',params={'sku':'1001'})).json()
            rejected_variant = (await client.get(f'/api/catalog-snapshots/{sid}',params={'sku':'1002'})).json()
            assert good['observed_at'] == CLOCK.isoformat() and good['listing_category_ids'] == []
            assert good['detail_observation']['nutrition']['basis'] == '100g'
            assert good['detail_observation']['nutrition']['protein'] == 1.6
            assert good['detail_observation']['nutrition']['fat'] == 0
            assert 'fiber' not in good['detail_observation']['nutrition']
            assert good['detail_observation']['observed_at'] != good['observed_at']
            assert rejected_mode['detail_observation']['state'] == 'context_unverified'
            assert rejected_variant['detail_observation']['state'] == 'variant_unverified'
            retrying = True
            recovered = await submit({**request,'snapshot_retry_details':True})
            observations = recovered['snapshot']['detail_observations']
            assert observations['full_kbju_skus'] == 2
            assert observations['category_missing_after_enrichment_skus'] == 1
            assert observations['unresolved_conflict_skus'] == 2
            assert observations['unresolved_category_conflict_skus'] == observations['unresolved_identity_conflict_skus'] == 1
            assert observations['full_kbju_without_conflicts_skus'] == 2
            updated = (await client.get(f'/api/catalog-snapshots/{sid}',params={'sku':'1000'})).json()['detail_observation']
            assert updated['category_ids'] == ['10','20']
            assert updated['last_conflicts']['categories'] == {
                'category_ids':['99'],'observed_at':updated['observed_at'],
            }
            assert updated['nutrition']['carbs'] == 20.2
            assert updated['category_observed_at'] == good['detail_observation']['category_observed_at']
            assert updated['nutrition_observed_at'] > good['detail_observation']['nutrition_observed_at']

            confirming = True
            recheck = await submit({**request,'snapshot_retry_details':True})
            assert recheck['details_attempted'] == 2
            assert recheck['snapshot']['detail_observations']['unresolved_conflict_skus'] == 1
            assert recheck['snapshot']['detail_observations']['unresolved_category_conflict_skus'] == 0
            confirmed = (await client.get(f'/api/catalog-snapshots/{sid}',params={'sku':'1000'})).json()['detail_observation']
            assert confirmed['last_conflicts']['categories'] == updated['last_conflicts']['categories'] | {
                'matched_again_at':confirmed['observed_at']}
            assert confirmed['category_observed_at'] == updated['category_observed_at']
        assert snapshots.page(sid,0) == initial_page
        assert calls == ['1000','1001','1002','1000','1001','1002','1000']
    finally:
        await jobs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('failure', 'source_stop', 'reason'), [
    (500, False, 'HTTP 500'), ('timeout', False, 'ReadTimeout'),
    ('protocol', False, 'RemoteProtocolError'), (429, True, 'HTTP 429'), (503, True, 'HTTP 503'),
])
async def test_magnit_card_failure_is_retryable_without_blocking_untouched_skus(tmp_path, failure, source_stop, reason):
    snapshots, sid = add_snapshot(tmp_path, CLOCK.isoformat())
    generations = CatalogGenerations(snapshots)
    initial_page = snapshots.page(sid, 0)
    calls = []

    async def native(url, *, params):
        sku = url.split('/')[-3]
        calls.append(sku)
        if len(calls) == 1:
            request = httpx.Request('GET', url)
            if failure == 'timeout':
                raise httpx.ReadTimeout('Timed out', request=request)
            if failure == 'protocol':
                raise httpx.RemoteProtocolError('Server closed the connection', request=request)
            httpx.Response(failure, request=request).raise_for_status()
        return {'id':sku, 'name':{'1000':'Батат','1001':'Рис'}[sku], 'storeCode':STORE.id,
                'pageUrl':f'https://magnit.ru/product/{sku}?shopCode={STORE.id}&shopType=1&catalogType=1',
                'categories':[10], 'price':1, 'isMissing':True}

    reader = SimpleNamespace(t=SimpleNamespace(json=native))
    request = PromotionScanRequest(source='magnit', store_ids=[STORE.id], record_snapshot=True,
                                   snapshot_id=sid, snapshot_detail_limit=2)
    result = await enrich_snapshot(reader, snapshots, generations, sid, STORE, '1', request, monotonic()+5)
    assert result['status'] == 'partial'
    assert result['stop_reason'] == reason and calls == ['1000']
    assert result['snapshot']['detail_observations']['verified_cards'] == 0
    if source_stop:
        assert result['details_attempted'] == 0 and not snapshots.details(sid)
        assert next(iter(snapshots.detail_candidates(sid))) == '1000'
        return

    assert result['details_attempted'] == 1
    trace = snapshots.trace(sid, '1000', clock=CLOCK)
    assert trace['detail_observation']['state'] == 'card_read_failed'
    assert trace['detail_observation']['last_failure_reason'] == reason
    assert trace['freshness']['stock']['availability'] == 'available'
    one_card = request.model_copy(update={'snapshot_detail_limit':1})
    await enrich_snapshot(reader, snapshots, generations, sid, STORE, '1', one_card, monotonic()+5)
    assert calls == ['1000','1001']
    retry = one_card.model_copy(update={'snapshot_retry_details':True})
    await enrich_snapshot(reader, snapshots, generations, sid, STORE, '1', retry, monotonic()+5)
    assert calls == ['1000','1001','1000']
    assert snapshots.trace(sid, '1000')['detail_observation']['state'] == 'verified'
    assert snapshots.page(sid, 0) == initial_page


@pytest.mark.asyncio
async def test_quantity_route_uses_whole_packages_and_keeps_other_flavours_and_units_out(tmp_path, monkeypatch):
    stamp = now()
    offers = [local_offer('1', 'Творог Простоквашино 5% 180 г', price_rub=50, observed_at=stamp),
              local_offer('2', 'Творог Простоквашино 5% 200 г', price_rub=65, observed_at=stamp),
              local_offer('3', 'Творог Простоквашино 2% 200 г', price_rub=20, observed_at=stamp),
              local_offer('4', 'Творог Простоквашино 5% 200 мл', price_rub=22, observed_at=stamp)]
    engine = make_engine(tmp_path, monkeypatch, [registry_item('magnit')],
                         {'magnit': SourceResult(source='magnit', status='ok', offers=offers)})
    app = FastAPI()
    install_shopping(app, engine, None)
    try:
        search = await engine.search(SearchRequest(query='творог', sources=['magnit']))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            result = await client.post(f"/api/search/{search['search_id']}/quantity", json={
                'reference':{'source':'magnit','offer_id':'1','store_id':'500','sales_channel':'magnit_in_store'},
                'amount':380, 'unit':'g'})
        assert result.status_code == 200
        first, second = result.json()['options']
        assert first['offer']['id'] == '2' and first['packages'] == 2 and first['total_rub'] == 130
        assert first['extra_amount'] == 20 and first['comparable_unit_price_rub'] == 325
        assert second['offer']['id'] == '1' and second['total_rub'] == 150
        assert second['extra_amount'] == 160 and second['comparable_unit_price_rub'] == 277.78
    finally:
        await engine.transport.close()


def test_volume_can_use_more_packs_when_promotion_lowers_the_total():
    offer = local_offer('1000', 'Творог 200 г', quantity_promotion=QuantityPromotion(
        price_rub=40, minimum_quantity=3, condition='От 3 упаковок'))
    need = Need(reference=Reference(source='magnit', offer_id='1000'), unit='g', amount=380)
    row = package_cost(offer, need, SearchRequest(query='творог'))
    assert row['total_rub'] == 120 and row['packages'] == 3 and row['extra_amount'] == 220
    assert row['promotion_condition'] == 'От 3 упаковок' and row['single_package_price_rub'] == 100


@pytest.mark.asyncio
async def test_search_discloses_branch_failures_and_unchecked_directory_points(tmp_path, monkeypatch):
    request = SearchRequest(query='батат', sources=['fixture_retail'], location={
        'address':'Москва, тест', 'latitude':55.75, 'longitude':37.62, 'radius_m':1000})
    checked = STORE.model_copy(update={'id':'checked'})
    empty = STORE.model_copy(update={'id':'empty', 'address':'Тестовая, 8', 'longitude':37.625})
    source = SourceResult(source='fixture_retail', status='ok', truncated=True,
        offers=[local_offer('1000', 'Батат', source='fixture_retail', store=checked, price_basis='kg')],
        stores=[checked, empty],
        browser_evidence={'branches':[{'store_id':'checked', 'state':'offers'}, {'store_id':'empty','state':'no_matches'}]})
    engine = make_engine(tmp_path, monkeypatch, [registry_item('fixture_retail')], {'fixture_retail':source})
    points = [
        {'source':'fixture_retail', 'id':ident, 'address':address, 'latitude':latitude, 'longitude':longitude}
        for ident, address, latitude, longitude in [
            ('checked', checked.address, checked.latitude, checked.longitude),
            ('new', 'Тестовая, 6', 55.751, 37.623), ('far', 'Другой район', 55.8, 37.62)]]
    monkeypatch.setattr(coverage_module, 'coverage_inventory', lambda sources, observations: {'stores':points})
    try:
        result = await engine.search(request)
        coverage = result['comparison_gaps']
        assert result['matched_offers'] == 1
        assert coverage['expected_branch_count'] is None and coverage['category_coverage'] == 'unknown'
        assert coverage['branch_count'] == 2
        report, = coverage['sources']
        assert report['reasons'] == ['partial_query']
        assert {(r['store']['id'],r['state']) for r in report['branches']} == {
            ('empty', 'no_matches'), ('new', 'not_checked_registry')}
        assert next(row for row in report['branches'] if row['store']['id']=='new')['observed_at'] is None
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('name,channel,scope', [
    ('chizhik','edadeal','published_promotions'),
    ('fasol','fasol_promotions','published_district_promotions'),
])
async def test_promotions_match_does_not_imply_ordinary_branch_catalog(tmp_path, monkeypatch, name, channel, scope):
    source = SourceResult(source=name, status='partial', stores=[STORE],
        offers=[local_offer('promotion', 'Батат', source=name, sales_channel=channel)],
        browser_evidence={'scope':scope, 'branches':[{'store_id':STORE.id, 'state':'offers'}]})
    engine = make_engine(tmp_path, monkeypatch, [registry_item(name)], {name:source})
    monkeypatch.setattr(coverage_module, 'coverage_inventory', lambda sources, observations: {'stores':[]})
    request = SearchRequest(query='батат', sources=[name])
    try:
        result = await engine.search(request)
        check, = result['sources']
        assert check['catalog_scope'] == scope
        assert check['branch_checks'][0]['state'] == 'prices_observed'
        assert not check['assortment_complete']
        assert result['comparison_gaps']['sources'][0]['reasons'] == [scope]
    finally:
        await engine.transport.close()
