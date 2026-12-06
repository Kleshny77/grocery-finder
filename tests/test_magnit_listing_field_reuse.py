from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_generations import CatalogGenerations
from grocery.catalog_progress import CatalogProgress
from grocery.deep_catalog import CATEGORY_SCOPE, CatalogSnapshots
from grocery.magnit_field_jobs import scheduled_card_candidates
from grocery.magnit_listing_fields import link_automatic_listing_fields, link_listing_fields, prioritize_listing_details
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


def saved_snapshots(tmp_path, case, *, donor_scope=CATEGORY_SCOPE, target_scope=CATEGORY_SCOPE):
    clock = datetime.now(timezone.utc)
    target_at = (clock - timedelta(minutes=1)).isoformat()
    donor_at = (clock - (timedelta(days=2) if case == 'expired' else timedelta(minutes=4))).isoformat()
    detail_at = (datetime.fromisoformat(donor_at) + timedelta(seconds=1)).isoformat()
    checked_at = (datetime.fromisoformat(detail_at) + timedelta(seconds=1)).isoformat()
    snapshots = CatalogSnapshots(CatalogProgress(tmp_path).path)

    def save(node, at, store, name, price, availability, gtin, *, urls=(), scope=CATEGORY_SCOPE):
        lineage = [PARENT] if node == PARENT else [PARENT,node]
        schema = 2 if node==MILK and case=='different-schema' else 1
        category = {**node,'path':lineage,'child_ids':[]} if scope==CATEGORY_SCOPE else None
        ident = snapshots.start('magnit',store,CHANNEL,{},40,scope=scope,schema=schema,category=category)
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
                                rows=rows,observed_at=at,category_echo=node if category else None)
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
    target_gtin = {'different-gtin':'4600000000015','unknown-target-gtin':None}.get(case,'4600000000008')
    donor = save(PARENT,donor_at,STORE,NAME,219.99,'available','4600000000008',scope=donor_scope)
    target = save(MILK,target_at,target_store,target_name,49.99,'unavailable',target_gtin,
                  urls=target_urls,scope=target_scope)
    photo = {'url':donor_url,'mime':'image/webp','sha256':sha256(WEBP).hexdigest(),
             'checked_at':checked_at,'state':'working'}
    snapshots.record_detail(donor,SKU,{
        'state':'verified','verified_name':NAME,'source_url':DETAIL_URL,
        'nutrition':NUTRITION,'photo_observation':photo,
        'photo_gallery':{'urls':[donor_url],'observed_at':detail_at},
        'stock_observation':{'availability':'available','evidence':'magnit_exact_pdp'},
    },detail_at)
    return snapshots,target,donor,photo,detail_at


def copy_direct_donor(snapshots, donor, *, gtin=None, nutrition=NUTRITION):
    context = snapshots.context(donor)
    copied = snapshots.start('magnit',context['store'],CHANNEL,{},40,scope=CATEGORY_SCOPE,category=context['category'])
    before = snapshots.pages(donor)[0]
    row, = before['rows']
    if gtin:
        row['offer']['gtin'] = gtin
    snapshots.record(copied,store=context['store'],channel=CHANNEL,offset=0,total=before['total'],next_offset=None,
                     rows=[row],observed_at=before['observed_at'],category_echo=before['category_echo'])
    detail = snapshots.details(donor,SKU)[SKU]
    snapshots.record_detail(copied,SKU,detail | {'nutrition':nutrition},detail['observed_at'])
    return copied


@pytest.mark.parametrize('case',['matching-object','different-branch','different-variant','different-object',
                                  'shared-preview','different-gtin','expired'])
def test_automatic_lookup_skips_only_fresh_exact_proof(tmp_path,case):
    snapshots,target,donor,_,detail_at = saved_snapshots(tmp_path,case)
    clock = datetime.now(timezone.utc)
    original = snapshots.pages(target)
    assert SKU in scheduled_card_candidates(snapshots,target,clock=clock)[0]
    assert link_automatic_listing_fields(snapshots,target,clock)==int(case=='matching-object')
    after = snapshots.manifest(target,clock=clock)
    assert snapshots.pages(target)==original and snapshots.details(target)=={}
    if case!='matching-object':
        assert 'reused_variant_evidence' not in after
        assert SKU in scheduled_card_candidates(snapshots,target,clock=clock)[0]
        return
    evidence = snapshots.trace(target,SKU,clock=clock)['reused_variant_evidence']
    assert evidence['automatic_donor_snapshot_ids']==[donor]
    assert evidence['exact_name']['observed_at']==detail_at
    assert evidence['photo']['donor_snapshot_id']==donor and evidence['nutrition']['donor_snapshot_id']==donor
    assert SKU not in scheduled_card_candidates(snapshots,target,clock=clock)[0]
    assert SKU in scheduled_card_candidates(snapshots,target,clock=clock+timedelta(days=2))[0]
    assert link_listing_fields(snapshots,target,donor)['donor_snapshot_id']==donor
    assert link_automatic_listing_fields(snapshots,target,clock)==0
    assert snapshots.manifest(target,clock=clock)['reused_variant_evidence']['donor_snapshot_id']==donor


@pytest.mark.parametrize('case',['matching-object','different-branch','different-variant','expired','quarantined'])
@pytest.mark.parametrize('target_scope,donor_scope',[(CATEGORY_SCOPE,'published_catalog'),('published_catalog',CATEGORY_SCOPE)])
def test_link_between_catalog_and_category_reuses_exact_fields_from_same_branch(tmp_path,case,target_scope,donor_scope):
    snapshots,target,donor,_,detail_at = saved_snapshots(tmp_path,case,donor_scope=donor_scope,target_scope=target_scope)
    clock = datetime.now(timezone.utc)
    if case=='quarantined':
        decision = CatalogGenerations(snapshots).finish_snapshot(donor,'snapshot_boundary_changed')
        assert decision['status']=='quarantined'
    baseline = snapshots.manifest(target,clock=clock)['field_coverage']
    assert SKU in scheduled_card_candidates(snapshots,target,clock=clock)[0]
    assert link_automatic_listing_fields(snapshots,target,clock)==int(case=='matching-object')
    manifest = snapshots.manifest(target,clock=clock)
    assert manifest['field_coverage']['price']==baseline['price']
    assert manifest['field_coverage']['availability']==baseline['availability']
    assert snapshots.details(target)=={}
    if case!='matching-object':
        assert 'reused_variant_evidence' not in manifest
        assert SKU in scheduled_card_candidates(snapshots,target,clock=clock)[0]
        return
    trace = snapshots.trace(target,SKU,clock=clock)['reused_variant_evidence']
    assert trace['automatic_donor_snapshot_ids']==[donor]
    assert trace['exact_name']['observed_at']==detail_at
    assert trace['nutrition']['observed_at']==detail_at
    assert trace['photo']['donor_snapshot_id']==donor
    assert SKU not in scheduled_card_candidates(snapshots,target,clock=clock)[0]
    pending = prioritize_listing_details(snapshots,target,{SKU:NAME,'777':'Новая позиция'},set(),True)
    assert list(pending)==['777',SKU]


def test_observed_photo_conflict_blocks_same_variant_reuse_until_the_image_changes(tmp_path):
    snapshots,target,donor,photo,detail_at = saved_snapshots(tmp_path,'matching-object')
    clock = datetime.now(timezone.utc)
    review = {'attribute':'flavor','catalog_value':'натуральный','photo_value':'клубника'}
    baseline = snapshots.manifest(target,clock=clock)['field_coverage']
    assert link_automatic_listing_fields(snapshots,target,clock)==1
    with pytest.raises(ValueError,match='photo_variant_conflict_image_unverified'):
        snapshots.record_photo_variant_conflict(donor,SKU,'b'*64,**review)
    assert snapshots.record_photo_variant_conflict(donor,SKU,photo['sha256'],**review)
    assert not snapshots.record_photo_variant_conflict(donor,SKU,photo['sha256'],**review)

    reopened = CatalogSnapshots(snapshots.path,read_only=True)
    for ident in (target,donor):
        manifest = reopened.manifest(ident,clock=clock)
        assert manifest['field_coverage']['working_photo']['confirmed']==0
        assert manifest['field_coverage']['exact_name']['confirmed']==1
        assert manifest['exact_photo_evidence']=={'cross_sku_shared_photo':0,'variant_conflict':1}
        trace = reopened.trace(ident,SKU,clock=clock)
        conflict = trace['exact_photo_evidence']
        assert conflict['state']=='variant_conflict'
        assert all(conflict['reviews'][0][field]==value for field,value in review.items())
        assert conflict['reviews'][0]['photo']['sha256']==photo['sha256']
        assert 'photo' not in trace.get('reused_variant_evidence',{})
    assert reopened.trace(donor,SKU,clock=clock)['detail_observation']['photo_observation']==photo
    assert reopened.manifest(target,clock=clock)['field_coverage']['price']==baseline['price']
    assert reopened.manifest(target,clock=clock)['field_coverage']['availability']==baseline['availability']
    assert SKU in scheduled_card_candidates(reopened,target,clock=clock)[0]

    later = (datetime.fromisoformat(detail_at)+timedelta(seconds=5)).isoformat()
    detail = snapshots.details(donor,SKU)[SKU]
    updated = photo | {'sha256':'b'*64,'checked_at':later}
    snapshots.record_detail(donor,SKU,detail | {'photo_observation':updated,
        'photo_gallery':{'urls':[updated['url']],'observed_at':later}},later)
    assert reopened.trace(target,SKU,clock=clock)['exact_photo_evidence']=={'source':'reused','state':'confirmed'}
    assert SKU not in scheduled_card_candidates(reopened,target,clock=clock)[0]


@pytest.mark.parametrize('kind',['nutrition','partial_nutrition','barcode'])
def test_automatic_lookup_reports_disagreeing_donors_instead_of_skipping_card(tmp_path,kind):
    snapshots,target,donor,_,_ = saved_snapshots(tmp_path,'unknown-target-gtin')
    altered = NUTRITION | ({'protein':6.1} if kind!='barcode' else {})
    if kind=='partial_nutrition':
        altered.pop('carbs')
    other = copy_direct_donor(snapshots,donor,gtin='4600000000015' if kind=='barcode' else None,
                              nutrition=altered)
    clock = datetime.now(timezone.utc)
    assert link_automatic_listing_fields(snapshots,target,clock)==2
    trace = snapshots.trace(target,SKU,clock=clock)
    assert trace['nutrition_evidence']=={'state':'conflicting','source':'catalog_automatic_snapshots'}
    assert SKU in scheduled_card_candidates(snapshots,target,clock=clock)[0]
    evidence = trace['reused_variant_evidence']
    assert set(evidence['automatic_donor_snapshot_ids'])=={donor,other}
    assert 'nutrition' not in evidence
    if kind=='barcode':
        assert evidence['automatic_identity_conflicts']==1
        assert 'identity_conflict' in evidence and 'photo' not in evidence and 'exact_name' not in evidence
    else:
        assert set(evidence['nutrition_conflict']['donor_snapshot_ids'])=={donor,other}
        assert 'photo' in evidence and 'exact_name' in evidence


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
