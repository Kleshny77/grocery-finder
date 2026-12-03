from datetime import datetime, timezone
import time

import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.deep_catalog import CatalogSnapshots, published_evidence
from grocery.magnit_scan import SORT, scan_snapshot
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


@pytest.mark.asyncio
async def test_existing_promotion_collector_resumes_after_interruption_without_double_count(tmp_path):
    class Source:
        calls = []
        async def post(self,path,body):
            i = body['pagination']['offset']
            self.calls.append(i)
            if i==40 and self.calls.count(40)==1:
                raise TimeoutError('probe')
            return {'pagination':{'offset':i,'limit':40,'hasMore':i==0,'nextOffset':40,'totalCount':41},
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
    assert source.calls == [0,40,40]


@pytest.mark.asyncio
async def test_catalog_order_is_sent_and_cannot_change_mid_snapshot(tmp_path):
    class Source:
        def __init__(self):
            self.sorts = []

        async def post(self, path, body):
            i = body['pagination']['offset']
            self.sorts.append(body['sort'])
            return {'pagination':{'offset':i,'limit':40,'hasMore':i==0,'nextOffset':40,'totalCount':41},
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
    assert source.sorts == [snapshot['sort'], snapshot['sort']]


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
    else:
        expected = [(0,40)] if case == 'budget' else [(0,40),(0,1),(1,39)]
        assert source.calls == expected and 'empty_prefix_probe' not in gap
