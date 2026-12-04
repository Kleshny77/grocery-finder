from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_progress import CatalogProgress
from grocery.deep_catalog import CATEGORY_SCOPE, CatalogSnapshots
from grocery.promotion_scan import install
from tests.test_catalog_category_audit import MILK, OTHER_STORE, PARENT, STORE
from tests.test_product_media import WEBP


SKU = '1003'
NAME = 'Йогурт натуральный 160 г'
NUTRITION = {'basis': '100g', 'kcal': 66, 'protein': 5.2, 'fat': 3, 'carbs': 4.5}
CHANNEL = 'magnit_in_store'
DETAIL_URL = f"https://magnit.ru/webgate/v2/goods/{SKU}/stores/{STORE['id']}?storetype=1&catalogtype=1"


def publisher_url(*, size=1600, image='a'*32, catalog=True):
    signature = ('A' if size == 1600 else 'B')*43
    directory = 'catalog/' if catalog else ''
    return (f'https://images-foodtech.magnit.ru/{signature}/rs:fit:{size}:{size}/plain/'
            f's3://img-dostavka/{directory}pim/goods/{SKU}/image/{image}.jpeg@webp')


def saved_snapshots(tmp_path, case):
    clock = datetime.now(timezone.utc)
    target_at = (clock - timedelta(minutes=1)).isoformat()
    donor_at = (clock - (timedelta(days=2) if case == 'expired' else timedelta(minutes=4))).isoformat()
    detail_at = (datetime.fromisoformat(donor_at) + timedelta(seconds=1)).isoformat()
    checked_at = (datetime.fromisoformat(detail_at) + timedelta(seconds=1)).isoformat()
    snapshots = CatalogSnapshots(CatalogProgress(tmp_path).path)

    def save(node, at, store, name, price, availability, gtin, *, urls=()):
        lineage = [PARENT] if node == PARENT else [PARENT,node]
        schema = 2 if node==MILK and case=='different-schema' else 1
        ident = snapshots.start('magnit',store,CHANNEL,{},40,scope=CATEGORY_SCOPE,schema=schema,
                                category={**node,'path':lineage,'child_ids':[]})
        package_g = 260 if name.endswith('260 г') else 160
        row = {'sku':SKU,'name':name,'price_state':'priced','availability':availability,'stock_observed_at':at,
               'offer':{'id':SKU,'name':name,'source':'magnit','sales_channel':CHANNEL,'store':store,
                        'store_context_verified':True,'price_basis':'package','price_rub':price,
                        'amount':package_g,'amount_unit':'g','gtin':gtin,'gtin_verified':True}}
        if urls:
            row['listing_photo_urls'] = list(urls)
        rows = [row]
        if node==MILK and case=='shared-preview':
            rows.append({**row,'sku':'1004','name':'Йогурт с клубникой 160 г',
                         'offer':{**row['offer'],'id':'1004','name':'Йогурт с клубникой 160 г'}})
        assert snapshots.record(ident,store=store,channel=CHANNEL,offset=0,total=len(rows)+1,next_offset=None,
                                rows=rows,observed_at=at,category_echo=node)
        return ident

    donor_url = publisher_url()
    match_url = publisher_url(size=400,catalog=False)
    wrong_url = publisher_url(size=400,image='b'*32,catalog=False)
    target_urls = {
        'different-object': [wrong_url],
        'different-primary': [wrong_url,match_url],
        'missing-listing-url': [],
    }.get(case,[match_url])
    target_store = OTHER_STORE if case=='different-branch' else STORE
    target_name = 'Йогурт натуральный 260 г' if case=='different-variant' else NAME
    target_gtin = '4600000000015' if case=='different-gtin' else '4600000000008'
    donor = save(PARENT,donor_at,STORE,NAME,219.99,'available','4600000000008')
    target = save(MILK,target_at,target_store,target_name,49.99,'unavailable',target_gtin,urls=target_urls)
    photo = {'url':donor_url,'mime':'image/webp','sha256':sha256(WEBP).hexdigest(),
             'checked_at':checked_at,'state':'working'}
    snapshots.record_detail(donor,SKU,{
        'state':'verified','verified_name':NAME,'source_url':DETAIL_URL,
        'nutrition':NUTRITION,'photo_observation':photo,
        'photo_gallery':{'urls':[donor_url],'observed_at':detail_at},
        'stock_observation':{'availability':'available','evidence':'magnit_exact_pdp'},
    },detail_at)
    return snapshots,target,donor,photo,detail_at


@pytest.mark.asyncio
@pytest.mark.parametrize('case',[
    'matching-object','different-object','different-primary','missing-listing-url','shared-preview',
    'different-branch','different-schema','different-variant','different-gtin','expired',
])
async def test_magnit_reuses_only_exact_listing_variant_with_matching_publisher_asset(tmp_path,case):
    snapshots,target,donor,photo,observed_at = saved_snapshots(tmp_path,case)
    route = f'/api/catalog-snapshots/{target}'
    original_pages = snapshots.pages(target)
    original_donor = snapshots.details(donor)
    summary_fields = ('exact_name','nutrition','photo')
    app = FastAPI()
    jobs = install(app,SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            before = (await client.get(route)).raise_for_status().json()
            trace_before = (await client.get(route,params={'sku':SKU})).raise_for_status().json()
            result = await client.post(route+'/field-reuse',json={'donor_snapshot_id':donor})
            if case=='matching-object':
                binding = {'target_snapshot_id':target,'donor_snapshot_id':donor}
                assert result.raise_for_status().json() == binding
                again = await client.post(route+'/field-reuse',json={'donor_snapshot_id':donor})
                assert again.raise_for_status().json() == binding
            elif case in {'different-branch','different-schema'}:
                assert result.status_code==422
            else:
                result.raise_for_status()
            manifest = (await client.get(route)).raise_for_status().json()
            trace = (await client.get(route,params={'sku':SKU})).raise_for_status().json()
    finally:
        await jobs.close()

    assert snapshots.pages(target)==original_pages
    assert snapshots.details(donor)==original_donor
    assert snapshots.details(target)=={}
    assert original_pages[0]['rows'][0]['offer']['price_rub']==49.99
    assert trace['observed_at']==trace_before['observed_at']
    assert trace['freshness']['price']['observed_at']==trace_before['freshness']['price']['observed_at']
    assert trace['freshness']['stock']['observed_at']==trace_before['freshness']['stock']['observed_at']
    assert trace['freshness']['stock']['availability']==trace_before['freshness']['stock']['availability']=='unavailable'
    assert trace['detail_observation'] is trace_before['detail_observation'] is None
    assert manifest['category_listing']==before['category_listing']
    assert not manifest['category_listing']['declared_count_matched']
    assert not manifest['published_catalog_complete'] and not manifest['shelf_assortment_complete']
    for field in ('assortment','price','availability'):
        assert manifest['field_coverage'][field]==before['field_coverage'][field]

    if case!='matching-object':
        assert not trace.get('reused_variant_evidence')
        summary = manifest.get('reused_variant_evidence') or {}
        assert not any(summary.get(field) for field in summary_fields)
        for field in ('exact_name','nutrition','working_photo'):
            assert manifest['field_coverage'][field]['confirmed']==0
        return

    summary = manifest['reused_variant_evidence']
    assert summary['donor_snapshot_id']==donor
    assert {field:summary[field] for field in summary_fields}==dict.fromkeys(summary_fields,1)
    evidence = trace['reused_variant_evidence']
    assert evidence['donor_snapshot_id']==donor
    assert evidence['exact_name']=={'value':NAME,'observed_at':observed_at,'source_url':DETAIL_URL}
    assert evidence['nutrition']=={'value':NUTRITION,'observed_at':observed_at,'source_url':DETAIL_URL,
                                  'source':'catalog_linked_snapshot'}
    assert evidence['photo']==photo | {'source_url':DETAIL_URL}
    for field in ('exact_name','nutrition','working_photo','complete_card'):
        assert manifest['field_coverage'][field]=={'confirmed':1,'total':1} | (
            {'bases':{'100g':1,'100ml':0}} if field=='nutrition' else {})


@pytest.mark.asyncio
async def test_magnit_does_not_keep_linked_nutrition_after_donor_conflict(tmp_path):
    snapshots,target,donor,photo,_ = saved_snapshots(tmp_path,'matching-object')
    original_pages = snapshots.pages(target)
    route = f'/api/catalog-snapshots/{target}'
    app = FastAPI()
    jobs = install(app,SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            (await client.post(route+'/field-reuse',json={'donor_snapshot_id':donor})).raise_for_status()
            trace = (await client.get(route,params={'sku':SKU})).raise_for_status().json()
            assert trace['reused_variant_evidence']['nutrition']['value']==NUTRITION

            conflict_at = datetime.now(timezone.utc).isoformat()
            snapshots.record_detail(donor,SKU,{
                'state':'verified','verified_name':NAME,'source_url':DETAIL_URL,
                'nutrition':NUTRITION | {'protein':6.1},
                'photo_gallery':{'urls':[photo['url']],'observed_at':conflict_at},
            },conflict_at)
            trace_after = (await client.get(route,params={'sku':SKU})).raise_for_status().json()
            manifest = (await client.get(route)).raise_for_status().json()
    finally:
        await jobs.close()

    evidence = trace_after['reused_variant_evidence']
    assert evidence['donor_snapshot_id']==donor and 'nutrition' not in evidence
    assert evidence['exact_name']['observed_at']==conflict_at
    assert evidence['photo']==photo | {'source_url':DETAIL_URL}
    assert manifest['reused_variant_evidence']=={
        'donor_snapshot_id':donor,'exact_name':1,'nutrition':0,'photo':1}
    assert manifest['field_coverage']['nutrition']['confirmed']==0
    assert snapshots.pages(target)==original_pages


@pytest.mark.asyncio
async def test_reuse_missing_snapshot_in_progress_only_database(tmp_path):
    CatalogProgress(tmp_path)
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            response = await client.post('/api/catalog-snapshots/' + 'a' * 32 + '/field-reuse',
                                         json={'donor_snapshot_id': 'b' * 32})
        assert response.status_code == 404
    finally:
        await jobs.close()
