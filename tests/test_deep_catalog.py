from contextlib import closing
from datetime import datetime, timezone
import json
import time

import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.deep_catalog import CATEGORY_SCOPE, CatalogSnapshots, published_evidence
from grocery.magnit_scan import SORT, magnit_detail_observation, scan_snapshot, validated_page
from grocery.models import Store
from grocery.promotion_scan import PromotionScanRequest

STAMP = '2026-12-03T00:00:00+00:00'
STORE = Store(id='500',name='Магнит',address='Москва, ул Тестовая, д 2',latitude=55.75,longitude=37.62,distance_m=10)
ROW = {'sku':'1','name':'Батат','price_state':'unsupported_price_basis','offer':None,'category_ids':['produce','seasonal']}


@pytest.mark.parametrize('scope',['address','search_results','published_promotions','published_catalog'])
def test_shelf_never_follows_automation_or_promotions(scope):
    evidence = published_evidence(scope=scope, revision='contract-1', full_positions=True,
        consistency=True, source_limited=False, shelf_reference=True)
    assert not evidence['shelf_assortment_complete']
    assert evidence['published_catalog_complete'] == (scope=='published_catalog')


def record(snapshots, ident, i, total, rows, **kwargs):
    return snapshots.record(ident,store=STORE.model_dump(),channel='magnit_in_store',
        offset=i,total=total,next_offset=None,rows=rows,observed_at=STAMP,**kwargs)


def test_scoped_zero_requires_category_echo_and_replay(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    echo = {'id':64047, 'title':'Яйца'}
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,40,
                            scope=CATEGORY_SCOPE,category={**echo,'path':[echo]})
    replay = {'category_id':echo['id'],'total':0,'ordered_sku_ids':[],'observed_at':STAMP}
    with pytest.raises(ValueError,match='category_context_mismatch'):
        record(snapshots,ident,0,0,[])
    with pytest.raises(ValueError,match='snapshot_category_head_mismatch'):
        record(snapshots,ident,0,0,[],category_echo=echo,
               category_head_replay={**replay,'ordered_sku_ids':['1']})
    with pytest.raises(ValueError,match='snapshot_category_head_mismatch'):
        record(snapshots,ident,0,0,[],category_echo=echo,
               category_head_replay={**replay,'ordered_variants_sha256':'0'*64})
    assert snapshots.pages(ident) == []
    assert record(snapshots,ident,0,0,[],category_echo=echo,category_head_replay=replay)
    manifest = snapshots.manifest(ident)
    assert manifest['category_listing']['declared_count_matched']
    assert manifest['category_listing']['head_rechecked']
    assert not manifest['category_listing']['head_variants_rechecked']
    assert not manifest['published_catalog_complete']
    assert not manifest['shelf_assortment_complete']


def test_manifest_protects_short_tail_duplicates_drifting_totals_and_exact_revision(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,2,revision='upstream-rev')
    assert snapshots.record(ident,store=STORE.model_dump(),channel='magnit_in_store',offset=0,total=3,
                             next_offset=2, rows=[ROW],observed_at=STAMP,source_revision='upstream-rev')
    assert record(snapshots,ident,2,3,[ROW],source_revision='upstream-rev')
    manifest = snapshots.manifest(ident)
    assert manifest['unique_skus']==1 and manifest['duplicate_rows']==1
    assert manifest['gaps']==[{'offset':0,'expected':2,'received':1,'reason':'source_short_page'}]
    assert not manifest['published_catalog_complete']
    assert manifest['overlapping_category_memberships']==1
    assert not record(snapshots,ident,2,3,[ROW],source_revision='upstream-rev')
    with pytest.raises(ValueError,match='snapshot_revision_changed'):
        record(snapshots,ident,2,3,[ROW],source_revision='next')
    with pytest.raises(ValueError,match='snapshot_invalid_window'):
        record(snapshots,ident,4,4,[],source_revision='upstream-rev')
    with pytest.raises(ValueError,match='snapshot_changed_window'):
        record(snapshots,ident,2,3,[dict(ROW,sku='2')],source_revision='upstream-rev')
    assert snapshots.trace(ident,'1')['state']=='no_comparable_price'
    assert snapshots.trace(ident,'999')['state']=='not_observed_in_snapshot'


@pytest.mark.parametrize('revision,source_limited,complete',[(None,False,False),('known',True,False),('known',False,True)])
def test_online_coverage_with_one_end_reached_still_needs_revision(tmp_path,revision,source_limited,complete):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,2,revision=revision)
    record(snapshots,ident,0,1,[ROW],source_revision=revision,source_limited=source_limited,
           category_counts={'produce':1,'seasonal':1})
    manifest = snapshots.manifest(ident)
    assert manifest['published_catalog_complete']==complete
    assert manifest['category_tree_observed']
    assert not manifest['shelf_assortment_complete']


def test_sku_funnel_distinguishes_unseen_normalization_query_and_price_age(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3)
    scoped = {'source':'magnit','sales_channel':'magnit_in_store','store':STORE.model_dump(),
              'store_context_verified':True}
    curd = dict(ROW, sku='3', name='Творог детский с фруктами',
        price_state='priced', offer=scoped | {'id':'3','name':'Творог с малиной 100 г','price_rub':49.0})
    rice = dict(ROW, sku='2', name='Рис круглозёрный 800 г',
        price_state='priced', offer=scoped | {'id':'2','name':'Рис круглозёрный 800 г','price_rub':129.0})
    record(snapshots,ident,0,3,[ROW,rice,curd])
    fresh = datetime(2026,12,3,1,tzinfo=timezone.utc)
    stale = datetime(2026,12,4,1,tzinfo=timezone.utc)
    assert snapshots.trace(ident,'1','батат',clock=fresh)['state']=='no_comparable_price'
    assert snapshots.trace(ident,'2','рис',clock=fresh)['state']=='comparable_price'
    assert snapshots.trace(ident,'2','рис',clock=stale)['state']=='price_stale'
    assert snapshots.trace(ident,'3','творог',clock=fresh)['state']=='query_filter'
    assert snapshots.trace(ident,'999','батат',clock=fresh)['state']=='not_observed_in_snapshot'


def test_retry_reads_failed_product_before_an_older_incomplete_label(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit', STORE.model_dump(), 'magnit_in_store', SORT, 3)
    record(snapshots, ident, 0, 2, [ROW, dict(ROW, sku='2', name='Картофель')])
    snapshots.record_detail(ident, '1', {'state':'verified', 'verified_name':ROW['name']}, STAMP)
    snapshots.record_detail(ident, '2', {'state':'card_read_failed'}, '2026-12-03T00:01:00+00:00')
    assert list(snapshots.detail_candidates(ident, retry=True)) == ['2', '1']


def test_unread_items_follow_a_failed_conditional_product(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit', STORE.model_dump(), 'magnit_in_store', SORT, 3)
    record(snapshots, ident, 0, 2, [dict(ROW, price_state='quantity_required'), dict(ROW, sku='2')])
    snapshots.record_detail(ident, '1', {'state':'card_not_found'}, STAMP)
    assert list(snapshots.detail_candidates(ident, quantity_skus={'1'})) == ['2']
    assert list(snapshots.detail_candidates(ident, retry=True, quantity_skus={'1'})) == ['1']


def test_retry_retains_observed_nutrition_and_records_conflicting_readings(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3)
    record(snapshots,ident,0,1,[ROW])
    category = ['produce']
    label = {'basis':'100g','kcal':20,'protein':1.6,'fat':0.5,'carbs':2}
    initial = {'state':'verified','category_ids':category,'nutrition':label}
    snapshots.record_detail(ident,'1',initial,STAMP)
    newer = '2026-12-03T00:01:00+00:00'
    contradictory = {'basis':'100ml','protein':1.9,'fat':1.5}
    snapshots.record_detail(ident,'1',{**initial,'nutrition':contradictory},newer)

    card = {'id':'1','name':ROW['name'],'storeCode':STORE.id,
            'pageUrl':f'https://magnit.ru/product/1?shopCode={STORE.id}&shopType=1&catalogType=1',
            'details':[{'type':'nutritionFactsType','name':'Пищевая ценность в 100 граммах',
                        'parameters':[{'name':'Белки','value':value}]} for value in ('1.6','1.9')]}
    same_card_conflict = magnit_detail_observation(card,'1',ROW['name'],STORE,'1')
    assert same_card_conflict['nutrition'] is None
    latest = '2026-12-03T00:02:00+00:00'
    snapshots.record_detail(ident,'1',same_card_conflict,latest)
    trace = snapshots.trace(ident,'1')['detail_observation']
    assert trace['nutrition'] == initial['nutrition'] and trace['nutrition_observed_at'] == STAMP
    assert trace['last_conflicts'] == {
        'nutrition':{'observed_at':newer, 'nutrition':contradictory,'changed_fields':['basis','fat','protein']},
        'nutrition_blocks':{'observed_at':latest},
    }
    observations = snapshots.manifest(ident)['detail_observations']
    assert observations['full_kbju_skus'] == 1
    assert observations['full_kbju_without_conflicts_skus'] == 0
    assert observations['unresolved_nutrition_conflict_skus'] == 1
    assert snapshots.detail_candidates(ident, retry=True) == {'1':ROW['name']}

    snapshots.record_detail(ident,'1',{'state':'context_unverified'},'2026-12-03T00:03:00+00:00')
    snapshots.record_detail(ident,'1',{**initial,'nutrition':{'basis':'100g','protein':1.6}},
                            '2026-12-03T00:04:00+00:00')
    assert snapshots.details(ident)['1']['last_conflicts'] == trace['last_conflicts']
    assert snapshots.detail_candidates(ident, retry=True) == {'1':ROW['name']}

    confirmed_at = '2026-12-03T00:05:00+00:00'
    snapshots.record_detail(ident,'1',initial,confirmed_at)
    confirmed = snapshots.details(ident)['1']
    assert confirmed['last_conflicts'] == {
        field:event | {'matched_again_at':confirmed_at} for field,event in trace['last_conflicts'].items()
    }
    assert confirmed['nutrition_observed_at'] == STAMP
    assert not snapshots.detail_candidates(ident, retry=True)
    observations = snapshots.manifest(ident)['detail_observations']
    assert observations['full_kbju_without_conflicts_skus'] == 1
    assert observations['unresolved_conflict_skus'] == 0

    snapshots.record_detail(ident,'1',{**initial,'nutrition':contradictory},'2026-12-03T00:06:00+00:00')
    assert snapshots.detail_candidates(ident, retry=True) == {'1':ROW['name']}


@pytest.mark.parametrize('retry_state',['card_read_failed','verified'])
def test_temporary_photo_failure_preserves_working_evidence(tmp_path,retry_state):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3)
    record(snapshots,ident,0,1,[ROW])
    sku = ROW['sku']
    photo = {'state':'working','url':'https://images-foodtech.magnit.ru/batat.webp',
             'sha256':'a'*64,'mime':'image/webp','checked_at':STAMP}
    verified = {'state':'verified','verified_name':ROW['name'],'category_ids':['produce'],
                'nutrition':{'basis':'100g','kcal':20,'protein':1.6,'fat':0.5,'carbs':2},
                'photo_observation':photo}
    snapshots.record_detail(ident,sku,verified,STAMP)

    retry_at = '2026-12-03T00:01:00+00:00'
    retry_photo = {'state':'unverified','checked_at':retry_at}
    retry = verified if retry_state=='verified' else {'state':retry_state}
    snapshots.record_detail(ident,sku,retry | {'photo_observation':retry_photo},retry_at)

    reopened = CatalogSnapshots(snapshots.path,read_only=True)
    detail = reopened.trace(ident,sku)['detail_observation']
    assert detail['photo_observation'] == photo
    assert detail['last_attempt_state'] == retry_state
    assert detail['photo_last_attempt'] == retry_photo
    assert reopened.manifest(ident)['field_coverage']['working_photo']['confirmed'] == 1
    assert not reopened.detail_candidates(ident,retry=True,verify_photos=True)

    missing_at = '2026-12-03T00:02:00+00:00'
    missing = {'state':'not_found','checked_at':missing_at}
    snapshots.record_detail(ident,sku,verified | {'photo_observation':missing},missing_at)
    detail = reopened.trace(ident,sku)['detail_observation']
    assert detail['photo_observation'] == missing and 'photo_last_attempt' not in detail
    assert reopened.manifest(ident)['field_coverage']['working_photo']['confirmed'] == 0


@pytest.mark.parametrize(('case','matched_by'), [
    ('same_url', ['url']),
    ('same_digest', ['sha256']),
    ('same_asset', ['asset']),
    ('distinct', []),
])
def test_native_magnit_photo_coverage_requires_distinct_variants(tmp_path,case,matched_by):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3)
    rows = [dict(ROW, name='Йогурт манго 150 г'),dict(ROW,sku='2',name='Йогурт малина 150 г')]
    record(snapshots,ident,0,2,rows)
    host = 'https://images-foodtech.magnit.ru'
    if case == 'same_asset':
        path = f'/plain/s3://img-dostavka/catalog/pim/goods/1/image/{"a"*32}.jpeg@webp'
        urls = [f'{host}/{"A"*43}/rs:fit:1600:1600{path}',f'{host}/{"B"*43}/rs:fit:400:400{path}']
    else:
        urls = [f'{host}/yogurt-1.webp',f'{host}/yogurt-{1 if case=="same_url" else 2}.webp']
    for row, url, digest in zip(rows,urls,('a'*64, ('a' if case=='same_digest' else 'b')*64)):
        photo = {'state':'working','url':url,'sha256':digest,'mime':'image/webp','checked_at':STAMP}
        alternate = f'{host}/alternate-{row["sku"]}.webp'
        gallery = {'urls':[url,alternate],'observed_at':STAMP}
        snapshots.record_detail(ident,row['sku'],{'state':'verified','verified_name':row['name'],
            'photo_observation':photo,'photo_gallery':gallery},STAMP)
        assert snapshots.record_gallery_photo(ident,row['sku'],gallery,
            photo | {'url':alternate},gallery_url=alternate)

    reopened = CatalogSnapshots(snapshots.path,read_only=True)
    manifest = reopened.manifest(ident)
    assert manifest['field_coverage']['working_photo'] == {'confirmed':0 if matched_by else 2,'total':2}
    assert manifest['exact_photo_evidence']['cross_sku_shared_photo'] == (2 if matched_by else 0)
    for row in rows:
        trace = reopened.trace(ident,row['sku'])
        assert trace['detail_observation']['photo_observation']['state'] == 'working'
        assert trace['exact_photo_evidence'] == (
            {'state':'cross_sku_shared_photo','matched_by':matched_by} if matched_by
            else {'state':'confirmed','source':'native'})


def test_shared_native_and_reused_photo_are_both_unconfirmed_in_same_snapshot(tmp_path):
    from grocery.magnit_listing_fields import link_listing_fields

    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    donor_category = {'id':640,'title':'Молочные продукты'}
    target_category = {'id':642,'title':'Йогурт'}
    donor = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3,
        scope=CATEGORY_SCOPE,category={**donor_category,'path':[donor_category]})
    target = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3,
        scope=CATEGORY_SCOPE,category={**target_category,'path':[donor_category,target_category]})
    preview = (f'https://images-foodtech.magnit.ru/{"A"*43}/rs:fit:1600:1600/plain/'
               f's3://img-dostavka/catalog/pim/goods/1/image/{"a"*32}.jpeg@webp')
    first = dict(ROW,name='Йогурт манго 150 г',listing_photo_urls=[preview])
    second = dict(ROW,sku='2',name='Йогурт малина 150 г')
    record(snapshots,donor,0,2,[first],category_echo=donor_category)
    record(snapshots,target,0,3,[first,second],category_echo=target_category)
    photo = {'state':'working','url':preview,'sha256':'a'*64,'mime':'image/webp','checked_at':STAMP}
    snapshots.record_detail(donor,'1',{'state':'verified','verified_name':first['name'],
        'source_url':f'https://magnit.ru/webgate/v2/goods/1/stores/{STORE.id}?storetype=1&catalogtype=1',
        'photo_gallery':{'urls':[preview],'observed_at':STAMP},'photo_observation':photo},STAMP)
    link_listing_fields(snapshots,target,donor)
    clock = datetime.fromisoformat('2026-12-03T00:01:00+00:00')
    assert snapshots.trace(target,'1',clock=clock)['reused_variant_evidence']['photo']['sha256'] == photo['sha256']

    native_url = 'https://images-foodtech.magnit.ru/other-pdp.webp'
    snapshots.record_detail(target,'2',{'state':'verified','verified_name':second['name'],
        'photo_observation':photo | {'url':native_url}},STAMP)
    manifest = snapshots.manifest(target,clock=clock)
    assert manifest['field_coverage']['working_photo']['confirmed'] == 0
    assert manifest['reused_variant_evidence']['photo'] == 0
    assert manifest['field_coverage']['exact_name']['confirmed'] == 2
    for sku in ('1','2'):
        trace = snapshots.trace(target,sku,clock=clock)
        assert trace['exact_photo_evidence'] == {'state':'cross_sku_shared_photo','matched_by':['sha256']}
        assert 'photo' not in trace.get('reused_variant_evidence',{})
    assert snapshots.manifest(donor,clock=clock)['field_coverage']['working_photo']['confirmed'] == 1


def test_magnit_photo_trace_and_manifest_pick_same_listing_when_clocks_tie(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,1)
    latest = dict(ROW,name='Батат белый')
    assert snapshots.record(ident,store=STORE.model_dump(),channel='magnit_in_store',offset=0,total=2,
                            next_offset=1,rows=[ROW],observed_at=STAMP)
    assert record(snapshots,ident,1,2,[latest])
    photo = {'state':'working','url':'https://images-foodtech.magnit.ru/batat-white.webp',
             'sha256':'a'*64,'mime':'image/webp','checked_at':STAMP}
    snapshots.record_detail(ident,ROW['sku'],
        {'state':'verified','verified_name':latest['name'],'photo_observation':photo},STAMP)

    manifest = snapshots.manifest(ident)
    trace = snapshots.trace(ident,ROW['sku'])
    assert manifest['field_coverage']['working_photo']['confirmed'] == 1
    assert trace['source_offset'] == 1 and trace['name'] == latest['name']
    assert trace['exact_photo_evidence'] == {'state':'confirmed','source':'native'}


def test_photo_variant_review_withholds_label_from_only_matching_name_and_verified_bytes(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    photo = {'state':'working','url':'https://images-foodtech.magnit.ru/back.webp',
             'sha256':'a'*64,'mime':'image/webp','checked_at':STAMP}
    nutrition = {'basis':'100g','kcal':100,'protein':17,'fat':2,'carbs':0}
    sku = ROW['sku']
    proof = {}
    names = ('Рыба с лимоном 150 г','Рыба с укропом 150 г')
    for name in names:
        ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3)
        record(snapshots,ident,0,1,[dict(ROW,name=name)])
        snapshots.record_detail(ident,sku,{'state':'verified','verified_name':name,
            'photo_observation':photo,'photo_gallery':{'urls':[photo['url']],'observed_at':STAMP}},STAMP)
        snapshots.record_package_label(ident,sku,photo['sha256'],name=name,package_amount=150,package_unit='g',
                                       gtin='4640167418681',nutrition=nutrition)
        assert snapshots.trace(ident,sku)['nutrition_evidence']['state']=='package_only'
        proof[name] = ident
    reviewed, other = (proof[name] for name in names)
    assert snapshots.record_photo_variant_conflict(reviewed,sku,photo['sha256'],
        attribute='flavor',catalog_value='лимон',photo_value='укроп')
    trace = snapshots.trace(reviewed,sku)
    assert trace['nutrition_evidence']['state']=='unknown'
    assert 'pictured_package_nutrition' not in trace
    assert snapshots.manifest(reviewed)['nutrition_evidence']['complete_card']['confirmed']==0
    assert snapshots.trace(other,sku)['nutrition_evidence']['state']=='package_only'
    assert snapshots.trace(other,sku)['exact_photo_evidence']['state']=='confirmed'


def test_variant_mismatch_retains_historical_label_and_requires_new_confirmation(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3)
    record(snapshots,ident,0,1,[ROW])
    sku = ROW['sku']
    label = {'basis':'100g','kcal':20,'protein':1.6,'fat':0.5,'carbs':2}
    photo = {'state':'working','url':'https://images-foodtech.magnit.ru/batat.webp',
             'sha256':'a'*64,'mime':'image/webp','checked_at':STAMP}
    verified = {'state':'verified','verified_name':ROW['name'],'category_ids':['produce'],
                'nutrition':label,'photo_observation':photo}
    snapshots.record_detail(ident,sku,verified,STAMP)
    assert snapshots.manifest(ident)['field_coverage']['nutrition']['confirmed'] == 1
    assert not snapshots.detail_candidates(ident,retry=True)

    different = {'id':sku,'name':'Батат белый','storeCode':STORE.id,
                 'pageUrl':f'https://magnit.ru/product/{sku}?shopCode={STORE.id}&shopType=1&catalogType=1'}
    rejected = magnit_detail_observation(different,sku,ROW['name'],STORE,'1')
    assert rejected['state'] == 'variant_unverified'
    rejected_at = '2026-12-03T00:01:00+00:00'
    snapshots.record_detail(ident,sku,rejected | {'photo_observation':{
        'state':'unverified','checked_at':rejected_at}},rejected_at)

    historical = snapshots.trace(ident,sku)['detail_observation']
    assert historical['last_attempt_state'] == 'variant_unverified'
    assert historical['nutrition'] == label and historical['nutrition_observed_at'] == STAMP
    assert historical['photo_observation'] == photo
    assert snapshots.manifest(ident)['field_coverage']['working_photo']['confirmed'] == 0
    coverage = snapshots.manifest(ident)['field_coverage']['nutrition']
    assert (coverage['confirmed'], snapshots.detail_candidates(ident,retry=True)) == (0, {sku:ROW['name']})

    snapshots.record_detail(ident,sku,{'state':'card_read_failed'},'2026-12-03T00:02:00+00:00')
    coverage = snapshots.manifest(ident)['field_coverage']
    assert all(coverage[field]['confirmed'] == 0 for field in ('exact_name','nutrition','working_photo'))
    assert snapshots.detail_candidates(ident,retry=True) == {sku:ROW['name']}

    identity_only = {key:value for key,value in verified.items() if key not in ('nutrition','photo_observation')}
    snapshots.record_detail(ident,sku,identity_only,'2026-12-03T00:03:00+00:00')
    coverage = snapshots.manifest(ident)['field_coverage']
    assert [coverage[field]['confirmed'] for field in ('exact_name','nutrition','working_photo')] == [1,0,0]
    assert snapshots.detail_candidates(ident,retry=True) == {sku:ROW['name']}

    new_stamp = '2026-12-03T00:04:00+00:00'
    snapshots.record_detail(ident,sku,verified | {'photo_observation':photo | {'checked_at':new_stamp}},new_stamp)
    coverage = snapshots.manifest(ident)['field_coverage']
    assert all(coverage[field]['confirmed'] == 1 for field in ('exact_name','nutrition','working_photo'))
    assert snapshots.trace(ident,sku)['detail_observation']['nutrition_observed_at'] == new_stamp
    assert not snapshots.detail_candidates(ident,retry=True,verify_photos=True)


@pytest.mark.parametrize(('name','amount','unit'),[
    ('Ветчина индейки 120 г',120,'g'),
    ('Яйца куриные С0 10 шт',10,'piece'),
])
def test_pictured_package_label_requires_exact_verified_image_and_keeps_catalog_nutrition(tmp_path,name,amount,unit):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,3)
    row = dict(ROW, name=name)
    sku = row['sku']
    record(snapshots,ident,0,1,[row])
    photo = {'state':'working','url':'https://images-foodtech.magnit.ru/back.webp',
             'sha256':'a'*64,'mime':'image/webp','checked_at':STAMP}
    nutrition = {'basis':'100g','kcal':100,'protein':17,'fat':2,'carbs':0}
    reading = {'name':row['name'],'gtin':'4640167418681','package_amount':amount,'package_unit':unit,'nutrition':nutrition}
    saved = {'state':'verified','verified_name':row['name'],
             'nutrition':{'basis':'100g','kcal':100,'protein':16,'fat':2},
             'photo_observation':photo,'photo_gallery':{'urls':[photo['url']],'observed_at':STAMP}}
    snapshots.record_detail(ident,sku,saved,STAMP)
    baseline = snapshots.manifest(ident)['field_coverage']
    for digest, change, error in (
        ('b'*64, {}, 'photo_unverified'),
        (photo['sha256'], {'gtin':'4640167418682'}, 'gtin_invalid'),
        (photo['sha256'], {'gtin':'0000000000000'}, 'gtin_invalid'),
        (photo['sha256'], {'package_amount':amount+1}, 'variant_mismatch'),
        (photo['sha256'], {'package_unit':'g' if unit=='piece' else 'piece'}, 'variant_mismatch'),
        (photo['sha256'], {'nutrition':nutrition | {'carbs':True}}, 'nutrition_invalid'),
    ):
        with pytest.raises(ValueError,match=f'package_label_{error}'):
            snapshots.record_package_label(ident,sku,digest,**(reading | change))

    legacy = {**reading,'gtin':'0000000000000','photo':photo,'recorded_at':STAMP}
    with closing(snapshots.connect()) as db, db:
        db.execute('INSERT INTO deep_package_labels VALUES (?,?,?,?)',
                   (ident,sku,photo['sha256'],json.dumps(legacy)))
    assert 'pictured_package_identity' not in snapshots.trace(ident,sku)
    assert snapshots.manifest(ident)['field_coverage'] == baseline

    identity_only = {key:value for key,value in reading.items() if key!='nutrition'}
    assert snapshots.record_package_label(ident,sku,photo['sha256'],**identity_only)
    first = snapshots.trace(ident,sku)
    assert first['pictured_package_identity']['gtin'] == reading['gtin']
    assert 'pictured_package_nutrition' not in first
    before_upgrade = snapshots.manifest(ident)
    assert before_upgrade['pictured_package_identity_coverage']['confirmed'] == 1
    assert before_upgrade['pictured_package_nutrition_coverage']['confirmed'] == 0
    assert before_upgrade['field_coverage'] == baseline
    partial = {field:value for field,value in nutrition.items() if field!='carbs'}
    assert snapshots.record_package_label(ident,sku,photo['sha256'],**(reading | {'nutrition':partial}))
    partial_trace = snapshots.trace(ident,sku)
    partial_label, = partial_trace['pictured_package_partial_labels']
    assert partial_label['nutrition'] == partial
    assert partial_label['branch_comparison']['different_fields'] == ['protein']
    assert partial_trace['nutrition_evidence']['state'] == 'conflicting'
    assert snapshots.manifest(ident)['pictured_package_nutrition_coverage']['confirmed'] == 0
    assert snapshots.record_package_label(ident,sku,photo['sha256'],**reading)
    assert not snapshots.record_package_label(ident,sku,photo['sha256'],**(reading | {'nutrition':partial}))
    assert not snapshots.record_package_label(ident,sku,photo['sha256'],**reading)
    assert not snapshots.record_package_label(ident,sku,photo['sha256'],**identity_only)
    with pytest.raises(ValueError,match='package_label_observation_conflict'):
        snapshots.record_package_label(ident,sku,photo['sha256'],**(reading | {'nutrition':nutrition | {'protein':16}}))

    reopened = CatalogSnapshots(snapshots.path,read_only=True)
    trace = reopened.trace(ident,sku)
    assert trace['detail_observation']['nutrition'] == saved['nutrition']
    label = trace['pictured_package_nutrition']
    assert label['nutrition'] == nutrition
    assert label['recorded_at'] == first['pictured_package_identity']['recorded_at']
    assert label['nutrition_recorded_at'] >= label['recorded_at']
    assert label['branch_comparison'] == {'state':'conflict','different_fields':['protein']}
    manifest = reopened.manifest(ident)
    assert manifest['field_coverage'] == baseline
    assert manifest['pictured_package_nutrition_coverage'] == {
        'confirmed':1,'total':1,'total_basis':'observed_skus','branch_comparison':{'conflict':1},
        'conflicting_skus':0,
    }

    second_url = 'https://images-foodtech.magnit.ru/back2.webp'
    third_url = 'https://images-foodtech.magnit.ru/back3.webp'
    gallery = {'urls':[photo['url'],second_url,third_url],'observed_at':'2026-12-03T00:00:10+00:00'}
    snapshots.record_detail(ident,sku,saved | {'photo_gallery':gallery},gallery['observed_at'])
    second_photo = photo | {'url':second_url,'sha256':'b'*64,'checked_at':'2026-12-03T00:00:20+00:00'}
    assert snapshots.record_gallery_photo(ident,sku,gallery,second_photo,gallery_url=second_url)
    assert snapshots.record_package_label(ident,sku,second_photo['sha256'],
                                          **(reading | {'nutrition':nutrition | {'carbs':1}}))
    conflict = reopened.trace(ident,sku)
    assert 'pictured_package_nutrition' not in conflict
    assert [row['nutrition']['carbs'] for row in conflict['conflicting_package_labels']] == [0,1]
    assert conflict['pictured_package_identity']['gtin'] == reading['gtin']
    coverage = reopened.manifest(ident)['pictured_package_nutrition_coverage']
    assert [coverage['confirmed'],coverage['conflicting_skus']] == [0,1]
    gone = {'state':'not_found','checked_at':'2026-12-03T00:00:30+00:00'}
    assert snapshots.record_gallery_photo(ident,sku,gallery,gone,gallery_url=second_url)
    assert reopened.trace(ident,sku)['pictured_package_nutrition'] == label

    other_package = photo | {'url':third_url,'sha256':'c'*64,'checked_at':'2026-12-03T00:00:40+00:00'}
    assert snapshots.record_gallery_photo(ident,sku,gallery,other_package,gallery_url=third_url)
    assert snapshots.record_package_label(ident,sku,other_package['sha256'],
                                          **(identity_only | {'gtin':'4607958074907'}))
    conflict = reopened.trace(ident,sku)
    assert 'pictured_package_identity' not in conflict and 'pictured_package_nutrition' not in conflict
    assert [row['gtin'] for row in conflict['conflicting_package_identities']] == [reading['gtin'],'4607958074907']
    manifest = reopened.manifest(ident)
    assert manifest['pictured_package_identity_coverage']['conflicting_skus'] == 1
    assert manifest['pictured_package_nutrition_coverage']['confirmed'] == 0

    later = '2026-12-03T00:01:00+00:00'
    snapshots.record_detail(ident,sku,saved | {
        'photo_gallery':{'urls':[photo['url']],'observed_at':later},
        'photo_observation':photo | {'sha256':'b'*64,'checked_at':later},
    },later)
    assert 'pictured_package_nutrition' not in reopened.trace(ident,sku)
    detached = reopened.trace(ident,sku)['nutrition_evidence']
    assert detached['state'] == 'unknown' and detached.get('values') is None
    assert reopened.manifest(ident)['nutrition_evidence']['confirmed'] == 0
    restored = '2026-12-03T00:02:00+00:00'
    snapshots.record_detail(ident,sku,saved | {
        'photo_gallery':{'urls':[photo['url']],'observed_at':restored},
        'photo_observation':photo | {'checked_at':restored},
    },restored)
    assert reopened.trace(ident,sku)['pictured_package_nutrition'] == label
    snapshots.record_detail(ident,sku,{'state':'variant_unverified'},'2026-12-03T00:03:00+00:00')
    assert 'pictured_package_nutrition' not in reopened.trace(ident,sku)
    assert reopened.manifest(ident)['pictured_package_nutrition_coverage']['confirmed'] == 0
    assert reopened.package_labels(ident,sku)[sku][photo['sha256']]['nutrition'] == nutrition
    assert reopened.trace(ident,sku)['nutrition_evidence'].get('values') is None
    assert reopened.manifest(ident)['nutrition_evidence']['confirmed'] == 0


def test_snapshot_combines_nutrition_sources_without_changing_individual_counters(tmp_path):
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    ident = snapshots.start('magnit',STORE.model_dump(),'magnit_in_store',SORT,40)
    full = {'basis':'100g','kcal':100,'protein':17,'fat':2,'carbs':0}
    partial = {field:value for field,value in full.items() if field!='carbs'}
    cases = [
        ('catalog_detail', full, None, 'catalog_only', 'catalog_detail'),
        ('catalog_listing', None, None, 'catalog_only', 'catalog_listing'),
        ('package', None, full, 'package_only', 'package_photo'),
        ('backfill', partial, full, 'package_only', 'package_photo'),
        ('agreement', full, full, 'agree', 'catalog_and_package'),
        ('different_value', full, full | {'protein':16}, 'conflicting', None),
        ('different_basis', full | {'basis':'100ml'}, full, 'conflicting', None),
        ('different_gtin', full, full, 'conflicting', None),
        ('partial_package', None, partial, 'unknown', None),
        ('partial_agreement', full, partial, 'catalog_only', 'catalog_detail'),
        ('partial_disagreement', full, partial | {'protein':16}, 'conflicting', None),
        ('partial_against_listing', partial, {'basis':'100g','carbs':1}, 'conflicting', None),
        ('two_partials_against_listing', partial, {'basis':'100g','kcal':100}, 'conflicting', None),
        ('catalog_internal_disagreement', partial | {'protein':16}, None, 'conflicting', None),
        ('assorted', full, None, 'unknown', None),
    ]
    rows = []
    for index, (case, *_rest) in enumerate(cases,1):
        sku = str(index)
        name = f'Напиток газированный {index} 250 мл' + (' в ассортименте' if case=='assorted' else '')
        offer = {'source':'magnit','sales_channel':'magnit_in_store','store':STORE.model_dump(),
                 'store_context_verified':True,'id':sku,'name':name,'price_rub':100}
        if case in {'catalog_listing','catalog_internal_disagreement','partial_against_listing',
                    'two_partials_against_listing','assorted'}:
            offer['nutrition'] = full
        rows.append(dict(ROW,sku=sku,name=name,price_state='priced',offer=offer,availability='available'))
    record(snapshots,ident,0,len(rows),rows)

    for row, (case, catalog, package, _state, _source) in zip(rows,cases,strict=True):
        sku = row['sku']
        main_url = f'https://images-foodtech.magnit.ru/{sku}/label.webp'
        second_url = f'https://images-foodtech.magnit.ru/{sku}/side.webp'
        main_photo = {'state':'working','url':main_url,'sha256':f'{int(sku):064x}',
                      'mime':'image/webp','checked_at':STAMP}
        gallery = {'urls':[main_url,second_url],'observed_at':STAMP}
        snapshots.record_detail(ident,sku,{'state':'verified','verified_name':row['name'],'nutrition':catalog,
                                'photo_gallery':gallery,'photo_observation':main_photo},STAMP)
        if package is not None:
            reading = {'name':row['name'],'gtin':'4640167418681','package_amount':250,
                       'package_unit':'ml','nutrition':package}
            assert snapshots.record_package_label(ident,sku,main_photo['sha256'],**reading)
            if case in {'agreement','different_gtin','two_partials_against_listing'}:
                second_photo = main_photo | {'url':second_url,'sha256':f'{int(sku)+100:064x}'}
                assert snapshots.record_gallery_photo(ident,sku,gallery,second_photo,gallery_url=second_url)
                if case=='different_gtin':
                    reading.update(gtin='4607958074907',nutrition=None)
                if case=='two_partials_against_listing':
                    reading['nutrition'] = {'basis':'100g','carbs':1}
                assert snapshots.record_package_label(ident,sku,second_photo['sha256'],**reading)

    reopened = CatalogSnapshots(snapshots.path,read_only=True)
    manifest = reopened.manifest(ident)
    combined = manifest['nutrition_evidence']
    assert {field:combined[field] for field in ('confirmed','total','catalog_only','package_only','agree','conflicting')} == {
        'confirmed':6,'total':15,'catalog_only':3,'package_only':2,'agree':1,'conflicting':7,
    }
    assert combined['bases'] == {'100g':6,'100ml':0}
    assert combined['complete_card'] == {'confirmed':6,'total':15}
    assert manifest['field_coverage']['nutrition']['confirmed'] == 11
    assert manifest['field_coverage']['complete_card'] == {'confirmed':11,'total':15}
    assert manifest['pictured_package_nutrition_coverage']['confirmed'] == 5
    assert manifest['pictured_package_identity_coverage']['conflicting_skus'] == 1

    for row, (case, _catalog, _package, state, source) in zip(rows,cases,strict=True):
        evidence = reopened.trace(ident,row['sku'])['nutrition_evidence']
        assert evidence['state'] == state, case
        if source is not None:
            assert evidence['source'] == source and evidence['values'] == full, case
        else:
            assert evidence.get('values') is None, case


@pytest.mark.parametrize(('pagination_fields', 'reason'), [
    ({'nextOffset': 1}, 'invalid_continuation'),
    ({'nextOffset': None, 'totalCount': True}, 'invalid_total'),
    ({'nextOffset': None}, None),
    ({}, None),
])
def test_magnit_terminal_page_validates_cursor_and_total(pagination_fields, reason):
    rows = [{'id': '123', 'storeCode': '500', 'catalogType': '1'}]
    data = {'items': rows, 'pagination': {
        'offset': 0, 'limit': 40, 'hasMore': False, 'totalCount': 1, **pagination_fields,
    }}
    if reason is not None:
        with pytest.raises(ValueError, match=reason):
            validated_page(data, '500', 0, set())
    else:
        assert validated_page(data, '500', 0, set()) == (rows, None, 1)


@pytest.mark.asyncio
async def test_existing_promotion_collector_resumes_after_interruption_without_double_count(tmp_path):
    class Source:
        calls = []
        async def post(self,path,body):
            i = body['pagination']['offset']
            self.calls.append(i)
            if i==40 and self.calls.count(40)==1:
                raise TimeoutError('probe')
            return {'pagination':{'offset':i,'limit':40,'hasMore':i==0,'nextOffset':40 if i==0 else None,'totalCount':41},
                'items':[{'id':str(j),'name':f'Творог {j} 200 г','price':12000,'quantity':3,
                          'storeCode':'500','catalogType':'1'} for j in range(i+1,min(41,i+40)+1)]}
    depth = CatalogProgress(tmp_path)
    source = Source()
    req = PromotionScanRequest(source='magnit',store_ids=['500'],record_snapshot=True,max_pages=2)
    first = await scan_snapshot(source,depth,req,[(STORE,'1')],time.monotonic()+3)
    assert first['snapshot']['unique_skus']==40 and first['snapshot']['next_unread_offset']==40
    second = await scan_snapshot(source,depth,req.model_copy(update={'snapshot_id':first['snapshot']['id'],'page_offset':0}),
                                 [(STORE,'1')],time.monotonic()+3)
    assert second['snapshot']['unique_skus']==41 and second['snapshot']['reached_tail']
    assert not second['snapshot']['published_catalog_complete']
    assert source.calls == [0,40,0,40]
    assert second['snapshot']['resume_boundary_checks'][0]['offset'] == 0


@pytest.mark.asyncio
async def test_catalog_order_is_sent_and_cannot_change_mid_snapshot(tmp_path):
    class Source:
        def __init__(self):
            self.sorts = []

        async def post(self, path, body):
            i = body['pagination']['offset']
            self.sorts.append(body['sort'])
            return {'pagination':{'offset':i,'limit':40,'hasMore':i==0,'nextOffset':40 if i==0 else None,'totalCount':41},
                'items':[{'id':str(j),'name':f'Творог {j} 200 г','price':12000,
                          'storeCode':'500','catalogType':'1'} for j in range(i+1,min(41,i+40)+1)]}
    depth = CatalogProgress(tmp_path)
    source = Source()
    req = PromotionScanRequest(source='magnit',store_ids=['500'],record_snapshot=True,
                               max_pages=1,snapshot_sort='popularity')
    first = await scan_snapshot(source,depth,req,[(STORE,'1')],time.monotonic()+3)
    snapshot = first['snapshot']
    assert snapshot['sort'] == {'order':'desc','type':'popularity'}
    resume = req.model_copy(update={'snapshot_id':snapshot['id'],'page_offset':40})
    rejected = await scan_snapshot(source,depth,resume.model_copy(update={'snapshot_sort':'price'}),
                                   [(STORE,'1')],time.monotonic()+3)
    assert rejected['stop_reason'] == 'snapshot_context_changed' and source.sorts == [snapshot['sort']]
    finished = await scan_snapshot(source,depth,resume,[(STORE,'1')],time.monotonic()+3)
    assert finished['snapshot']['unique_skus'] == 41
    assert finished['snapshot']['snapshot_decision']['reason'] == 'source_revision_missing'
    assert source.sorts == [snapshot['sort']]*3


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['confirmed','reordered','budget','short_neighbor'])
async def test_magnit_checks_the_transition_across_the_probed_prefix(tmp_path,case):
    from grocery.budget import Budget, consume, current_budget

    calls = []

    class Source:
        async def post(self,path,body):
            consume()
            page = body['pagination']
            offset, limit = page['offset'], page['limit']
            calls.append((offset,limit))
            ids = [str(position-8) for position in range(offset,offset+limit)
                   if position>=9 and (case!='short_neighbor' or position!=40)]
            if (offset,limit)==(9,40) and case=='reordered':
                ids[0], ids[1] = ids[1], ids[0]
            return {'pagination':{'offset':offset,'limit':limit,'totalCount':115 if ids else 0,'hasMore':bool(ids),
                                   'nextOffset':offset+limit+(limit-len(ids)) if ids else None},
                    'items':[{'id':sku,'name':f'Творог {sku} 200 г','price':12000,'quantity':3,
                              'storeCode':'500','catalogType':'1'} for sku in ids]}

    depth = CatalogProgress(tmp_path)
    req = PromotionScanRequest(source='magnit',store_ids=['500'],record_snapshot=True,max_pages=2)
    token = current_budget.set(Budget(4 if case=='budget' else 5))
    try:
        result = await scan_snapshot(Source(),depth,req,[(STORE,'1')],time.monotonic()+5)
    finally:
        current_budget.reset(token)
    snapshot = result['snapshot']
    assert snapshot['unique_skus'] == (70 if case=='short_neighbor' else 71)
    assert not snapshot['published_catalog_complete']
    assert snapshot['gaps'][0]['empty_prefix_probe']['positions'] == 9
    expected_calls = [(0,40),(0,9),(9,31),(40,40)]
    if case in {'budget','short_neighbor'}:
        assert calls == expected_calls and not snapshot['prefix_transition_checks']
        assert result['stop_reason'] is None
        return
    assert calls == expected_calls + [(9,40)]
    transition, = snapshot['prefix_transition_checks']
    assert (transition['offset'],transition['rows'],transition['reported_total']) == (9,40,115)
    assert transition['status'] == ('confirmed' if case=='confirmed' else 'unconfirmed')
    if case=='reordered':
        assert result['stop_reason'] == 'snapshot_boundary_changed'


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['localized','different_branch','budget'])
async def test_magnit_localizes_only_an_anchored_empty_prefix(tmp_path,case):
    from grocery.budget import Budget, consume, current_budget

    class Source:
        def __init__(self):
            self.calls = []

        async def post(self,path,body):
            consume()
            page = body['pagination']
            offset,limit = page['offset'],page['limit']
            self.calls.append((offset,limit))
            assert body['storeCode'] == STORE.id and body['catalogType'] == '1' and body['sort'] == SORT
            if (offset,limit) == (0,1):
                return {'pagination':{**page,'hasMore':False,'nextOffset':None,'totalCount':0},'items':[]}
            if offset == 40:
                return {'pagination':{**page,'hasMore':False,'nextOffset':None,'totalCount':41},
                        'items':[{'id':'40','name':'Творог 40 200 г','price':12000,
                                  'storeCode':STORE.id,'catalogType':'1'}]}
            branch = '999' if offset and case == 'different_branch' else STORE.id
            return {'pagination':{**page,'hasMore':True,'nextOffset':41 if not offset else 40,'totalCount':41},
                'items':[{'id':str(j),'name':f'Творог {j} 200 г','price':12000,
                          'storeCode':branch,'catalogType':'1'} for j in range(1,40)]}

    source = Source()
    depth = CatalogProgress(tmp_path)
    request = PromotionScanRequest(source='magnit',store_ids=[STORE.id],record_snapshot=True,max_pages=1)
    token = current_budget.set(Budget(2 if case == 'budget' else 3))
    try:
        result = await scan_snapshot(source,depth,request,[(STORE,'1')],time.monotonic()+10)
    finally:
        current_budget.reset(token)
    snapshot = result['snapshot']
    assert snapshot['unique_skus'] == 39 and snapshot['reported_total'] == 41
    assert snapshot['next_unread_offset'] == 40 and not snapshot['published_catalog_complete']
    gap, next_window = snapshot['gaps']
    assert next_window == {'offset':40,'expected':1,'received':0,'reason':'not_requested'}
    assert gap['reason'] == 'source_short_page'
    if case == 'localized':
        assert source.calls == [(0,40),(0,1),(1,39)]
        assert gap['empty_prefix_probe'] == {'offset':0,'positions':1,'prefix_reported_total':0,
            'suffix_offset':1,'suffix_rows':39,'source_next_offset':41}
        saved = CatalogSnapshots(depth.path).manifest(snapshot['id'])
        assert saved['gaps'] == snapshot['gaps']

        # The client may retry the already saved first window after losing its response.
        resume = request.model_copy(update={'snapshot_id':snapshot['id'],'page_offset':0})
        resumed = (await scan_snapshot(source,depth,resume,[(STORE,'1')],time.monotonic()+10))['snapshot']
        assert source.calls == [(0,40),(0,1),(1,39),(0,40),(40,40)]
        assert resumed['gaps'] == [gap] and resumed['unique_skus'] == 40
        check, = resumed['resume_boundary_checks']
        assert check['offset'] == 0 and check['next_offset'] == 40
        assert resumed['reached_tail'] and not resumed['published_catalog_complete']
    else:
        expected = [(0,40)] if case == 'budget' else [(0,40),(0,1),(1,39)]
        assert source.calls == expected and 'empty_prefix_probe' not in gap


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['replacement','reorder','variant','page_size','overlap_next','price_only','budget'])
async def test_magnit_resume_checks_the_saved_boundary_before_recording_more(tmp_path,case):
    from grocery.budget import Budget, consume, current_budget

    class Source:
        def __init__(self):
            self.calls = []

        async def post(self,path,body):
            consume()
            offset = body['pagination']['offset']
            self.calls.append(offset)
            sku_ids = list(range(1,41)) if offset == 0 else [41]
            if self.calls.count(0) == 2 and offset == 0:
                if case == 'replacement':
                    sku_ids[0] = 900
                elif case == 'reorder':
                    sku_ids[:2] = [2,1]
            if offset == 40 and case == 'overlap_next':
                sku_ids = [40]
            price = 99999 if case == 'price_only' and self.calls.count(0) == 2 else 12000
            limit = 20 if case == 'page_size' and self.calls.count(0) == 2 else 40
            items = [{'id':str(sku),'name':f'Творог {sku} 200 г','price':price,
                      'storeCode':STORE.id,'catalogType':'1'} for sku in sku_ids]
            if case == 'variant' and offset == 0 and self.calls.count(0) == 2:
                items[0]['name'] = 'Творог 1 400 г'
            return {'pagination':{'offset':offset,'limit':limit,'hasMore':offset==0,
                    'nextOffset':40 if offset==0 else None,'totalCount':41},
                'items':items}

    depth = CatalogProgress(tmp_path)
    source = Source()
    request = PromotionScanRequest(source='magnit',store_ids=[STORE.id],record_snapshot=True,max_pages=1)
    first = await scan_snapshot(source,depth,request,[(STORE,'1')],time.monotonic()+3)
    sid = first['snapshot']['id']
    snapshots = CatalogSnapshots(depth.path)
    saved_page = snapshots.page(sid,0)

    token = current_budget.set(Budget(1 if case == 'budget' else 2))
    try:
        continuation = request.model_copy(update={'snapshot_id':sid,'page_offset':40})
        result = await scan_snapshot(source,depth,continuation,[(STORE,'1')],time.monotonic()+3)
    finally:
        current_budget.reset(token)
    snapshot = result['snapshot']
    assert snapshot['reported_total'] == 41 and not snapshot['published_catalog_complete']
    assert snapshots.page(sid,0) == saved_page
    if case == 'price_only':
        boundary, = snapshot['resume_boundary_checks']
        assert boundary['offset'] == 0 and boundary['next_offset'] == 40 and boundary['rows'] == 40
        assert boundary['variants_rechecked'] is True
        assert snapshot['unique_skus'] == 41 and snapshot['reached_tail']
        assert source.calls == [0,0,40]
        return

    assert snapshot['unique_skus'] == 40 and snapshot['next_unread_offset'] == 40
    assert not snapshot['resume_boundary_checks']
    assert snapshots.page(sid,40) is None
    if case == 'budget':
        assert source.calls == [0] and result['stop_reason'] == 'budget'
        assert snapshot['snapshot_decision'] is None
    else:
        expected = {'overlap_next':'repeated_page','page_size':'page_context_mismatch'}.get(case,'snapshot_boundary_changed')
        assert source.calls == ([0,0,40] if case == 'overlap_next' else [0,0])
        assert result['stop_reason'] == expected
        assert snapshot['snapshot_decision']['status'] == 'quarantined'


def test_magnit_package_label_projects_only_into_the_proved_branch_variant(tmp_path):
    from datetime import timedelta

    from grocery.catalog_labels import apply_product_labels, verified_label_origin
    from grocery.models import Nutrition, Offer, now
    from grocery.product_media import attach_photo

    stamp = now()
    photo = {'state':'working','url':'https://images-foodtech.magnit.ru/back.webp',
             'sha256':'a'*64,'mime':'image/webp','checked_at':stamp}
    values = {'basis':'100g','kcal':340,'protein':13,'fat':2.5,'carbs':61}
    old = Offer(id='1', source='magnit', sales_channel='magnit_in_store', name='Гречка 5пак*80г',
                price_rub=89.99, amount=400, amount_unit='g', store=STORE, stock=5, stock_observed_at=stamp,
                observed_at=stamp, store_context_verified=True, fulfillment='pickup')
    attach_photo(old, old.id, old.name, [photo['url']], stamp)
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')

    def record_label(nutrition):
        store = STORE.model_dump()
        ident = snapshots.start('magnit',store,'magnit_in_store',SORT,3)
        row = dict(ROW, name=old.name, price_state='current', offer=old.model_dump())
        snapshots.record(ident,store=store,channel='magnit_in_store',offset=0,total=1,
                         next_offset=None,rows=[row],observed_at=stamp)
        detail = {'state':'verified','verified_name':old.name,'photo_observation':photo,
                  'photo_gallery':{'urls':[photo['url']],'observed_at':stamp},
                  'source_url':f'https://magnit.ru/webgate/v2/goods/{old.id}/stores/{STORE.id}?storetype=1&catalogtype=1'}
        snapshots.record_detail(ident,old.id,detail,stamp)
        snapshots.record_package_label(ident,old.id,photo['sha256'],name=old.name,gtin='4607016245485',
                                       package_amount=400,package_unit='g',nutrition=nutrition)
        return ident

    ident = record_label(values)
    other_store = STORE.model_copy(update={'address':'Москва, ул Тестовая, д 3'})
    incompatible = old.model_copy(update={'nutrition':Nutrition(basis='100ml', protein=13)})
    expired = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
    old_gallery = old.model_copy(deep=True)
    old_gallery.metrics['product_photo']['observed_at'] = expired
    foreign = [
        old.model_copy(update={'store':other_store}),
        old.model_copy(update={'amount':80}),
        old.model_copy(update={'sales_channel':'direct'}),
        old.model_copy(update={'gtin':'4640167418681', 'gtin_verified':True}),
        incompatible, old_gallery,
    ]
    projected, *untouched = apply_product_labels(tmp_path, [old,*foreign])
    assert untouched == foreign
    assert projected.nutrition == Nutrition.model_validate(values)
    assert projected.model_dump(exclude={'nutrition','metrics'}) == old.model_dump(exclude={'nutrition','metrics'})
    assert verified_label_origin(projected)['observed_at'] == stamp
    assert verified_label_origin(projected)['photo_sha256'] == photo['sha256']
    assert old.nutrition.basis == 'unknown'
    partial = old.model_copy(update={'nutrition':Nutrition(basis='100g', protein=13, fiber=5)})
    assert apply_product_labels(tmp_path, [partial])[0].nutrition == Nutrition.model_validate(values | {'fiber':5})

    changed_gallery = projected.model_copy(deep=True)
    changed_gallery.metrics['product_photo']['images'] = ['https://images-foodtech.magnit.ru/new.webp']
    assert apply_product_labels(tmp_path,[changed_gallery])[0].nutrition.basis == 'unknown'

    second = record_label(values | {'carbs':60})
    assert apply_product_labels(tmp_path, [projected])[0] == old
    snapshots.record_photo_variant_conflict(second,old.id,photo['sha256'],attribute='package',
                                            catalog_value='5 пакетов',photo_value='4 пакета')
    assert apply_product_labels(tmp_path, [projected])[0] == old
    assert 'pictured_package_nutrition' not in snapshots.trace(ident,old.id)
