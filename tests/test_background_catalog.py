from datetime import datetime, timedelta, timezone
import pytest
from grocery.background_catalog import validate_background_batch
from grocery.engine import Engine
from grocery.models import SearchRequest, SourceResult
from grocery.providers import SOURCE_CATALOG
from grocery.amwine import shops_from_html

# Historical ingestion contract tested with an explicit fixture, never enabled in production.
LEGACY_CATALOG=[{**item, "background_web_supported":True, "catalog_implemented":False} if item["id"]=="krasnoe_beloe" else item for item in SOURCE_CATALOG]
from grocery.nearby import nearby_inventory


def observation(store='3743488'):
    return dict(source='krasnoe_beloe',query='кола',scope='store',
        selected_store=dict(id=store,name='КБ',address='Москва, Амурская 1А к2',latitude=55.807897,longitude=37.758755),
        page_url='https://krasnoeibeloe.ru/catalog/',captured_at=datetime.now(timezone.utc).isoformat(),
        context_evidence='В шапке выбран магазин Амурская 1А к2',truncated=True,
        products=[dict(id='abc',name='Кола 1 л',url='https://krasnoeibeloe.ru/catalog/cola/',price_rub=80,
            amount=1000,amount_unit='ml',availability_evidence='Остаток не проверялся')])


def test_batch_keeps_same_product_at_different_branches_and_unknown_stock():
    result=validate_background_batch([observation('a'),observation('b')],SearchRequest(query='кола'),LEGACY_CATALOG)
    assert [o.id for o in result.offers]==['a:abc','b:abc']
    assert all(o.availability=='unknown' and o.catalog_context_verified for o in result.offers)
    assert all(o.unit_price==80 for o in result.offers)


@pytest.mark.parametrize('change', ['old','foreign_host','wrong_query','wrong_address'])
def test_untrusted_or_stale_observation_cannot_enter_comparison(change):
    row=observation()
    if change=='old':row['captured_at']=(datetime.now(timezone.utc)-timedelta(minutes=6)).isoformat()
    if change=='foreign_host':row['products'][0]['url']='https://example.com/product'
    if change=='wrong_query':row['query']='творог'
    if change=='wrong_address':row.update(scope='delivery',selected_address='Москва, Амурская 1А к1',selected_store=None)
    with pytest.raises(ValueError):validate_background_batch([row],SearchRequest(query='кола'),LEGACY_CATALOG)


@pytest.mark.asyncio
async def test_web_only_source_requires_validated_fresh_supplement(tmp_path):
    engine=Engine(tmp_path)
    try:
        first=await engine.search(SearchRequest(query='кола',sources=['krasnoe_beloe']))
        assert first['matched_offers']==0
        assert first['background_web_tasks'] == []  # No agent-operated browser supplements.
        assert first['browser_tasks']==[]
        engine.catalog=LEGACY_CATALOG
        request=engine.get_search_request(first['search_id'])
        result=validate_background_batch([observation()],request,engine.catalog)
        final=await engine.replace_browser_source(first['search_id'],result)
        source=next(r for r in final['sources'] if r['id']=='krasnoe_beloe')
        assert source['catalog_received'] and source['nearby_catalog_offer_count']==1
        assert not source['catalog_implemented']  # Never pretend it is an HTTP adapter.
        assert final['matched_offers']==1 and final['background_web_tasks']==[]
        assert final['groups']['nearby_catalog'][0]['observed_at']==result.offers[0].observed_at
    finally:await engine.transport.close()


def test_map_is_not_catalog_and_yarche_physical_is_not_closed():
    data=nearby_inventory()
    identities = {(r['source'], r['id']) for r in data['stores']}
    assert {('krasnoe_beloe','3743488'), ('pyaterochka','37PB')} <= identities
    assert data['radius_m'] == 3000
    assert all(r['distance_m']<=data['radius_m'] for r in data['stores'])
    assert any(r['evidence']=='map_candidate' and not r['has_dated_price_example'] for r in data['stores'])
    assert not next(r for r in SOURCE_CATALOG if r['id']=='yarche').get('service_closed')
    assert next(r for r in SOURCE_CATALOG if r['id']=='yarche_online')['service_closed']


def test_amwine_store_literal_is_data_not_executable():
    assert shops_from_html("window.Adinadin.shops = [{'ID':'1','ACTIVE':'Y','x':null}]; \n")[0]['x'] is None
    with pytest.raises(ValueError):shops_from_html("window.Adinadin.shops = [dangerous()]; \n")


def test_mapped_store_identity_requires_exact_known_branch():
    row=observation()
    row.update(source='bristol', page_url='https://bristol.ru/search?s=кола', store_identity_basis='mapped_address')
    row['selected_store']=dict(id='5408a465-e339-11e8-811c-70106f431230',name='Бристоль',address='г Москва, ш Щёлковское, д 4',latitude=55.803702,longitude=37.759713)
    row['products'][0]['url']='https://bristol.ru/product/231'
    # Production now uses the autonomous API and rejects manual supplements.
    with pytest.raises(ValueError):validate_background_batch([row],SearchRequest(query='кола'),LEGACY_CATALOG)
    registry=[{**item,'background_web_supported':True} if item['id']=='bristol' else item for item in SOURCE_CATALOG]
    result=validate_background_batch([row],SearchRequest(query='кола'),registry)
    assert result.offers[0].store.distance_m==517
    assert any('bristol.ru' in url for url in result.offers[0].evidence_urls)
    row['selected_store']['address']='Москва, Щёлковское шоссе, 8'
    with pytest.raises(ValueError):validate_background_batch([row],SearchRequest(query='кола'),registry)
