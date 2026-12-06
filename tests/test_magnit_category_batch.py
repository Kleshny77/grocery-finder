from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from hashlib import sha256

import httpx
import pytest

from grocery.budget import consume
from grocery.coverage_journal import CoverageJournal
from grocery.deep_catalog import CATEGORY_SCOPE, CatalogSnapshots
from grocery.magnit_field_jobs import next_magnit_field_job, scheduled_card_candidates
from grocery.magnit_scan import SORT
from grocery.promotion_scan import PromotionScanRequest
from tests.test_magnit_category_snapshot import (
    BODY,
    DAIRY,
    EGGS,
    MILK,
    STORE,
    MagnitCategoryAPI,
    native_label,
    scan_client,
    submit_snapshot,
)
from tests.test_product_media import WEBP, png


EGGS_ID = EGGS['id']
MILK_ID = MILK['id']
DAIRY_ID = DAIRY['id']
LOCATOR = ('locator',)
MENU = ('menu',)


class MagnitBatchAPI(MagnitCategoryAPI):
    def __init__(self, *, replace_menu=False, refused_status=None, short_tail=False, bad_first_eggs=False, retry_after=None):
        super().__init__(short_suffix='reordered' if short_tail else None)
        self.calls = []
        self.replace_menu = replace_menu
        self.refused_status = refused_status
        self.bad_first_eggs = bad_first_eggs
        self.retry_after = retry_after

    async def read(self, url, *, method='GET', params=None, json=None, **kwargs):
        path = urlsplit(url).path
        if path == '/webgate/v1/stores-facade/search/detail':
            self.calls.append(LOCATOR)
        elif path == f'/webgate/v3/categories/store/{STORE.id}':
            self.rename_milk = self.replace_menu and MENU in self.calls
            self.calls.append(MENU)
        else:
            assert path == '/webgate/v2/goods/search' and method == 'POST'
            category, = json['categories']
            offset = json['pagination']['offset']
            self.calls.append(('category', category, offset))
            if category in (MILK_ID, DAIRY_ID):
                consume()
                assert json['storeCode'] == STORE.id
                assert json['storeType'] == json['catalogType'] == '1'
                assert json['sort'] == SORT and not json.get('term')
                assert offset == 0 and json['pagination']['limit'] == 40
                products = [{'id': str(sku), 'name': f'Молоко {sku} 500 мл', 'price': 8500,
                             'quantity': 4, 'storeCode': STORE.id, 'catalogType': '1'}
                            for sku in (2001, 2002)]
                return {'category': MILK if category == MILK_ID else DAIRY, 'items': products, 'pagination': {
                    **json['pagination'], 'hasMore': False, 'nextOffset': None, 'totalCount': 2}}
            if category == EGGS_ID and self.bad_first_eggs:
                consume()
                return {'category': EGGS, 'items': []}
            if category == EGGS_ID and self.refused_status is not None:
                consume()
                request = httpx.Request(method, url)
                headers = {'Retry-After':self.retry_after} if self.retry_after else {}
                response = httpx.Response(self.refused_status, request=request, headers=headers)
                response.raise_for_status()
            assert category == EGGS_ID, 'later category should not reach the publisher'
        return await super().read(url, method=method, params=params, json=json, **kwargs)


def batch_body(*categories, max_requests=12):
    request = {key: value for key, value in BODY.items() if key != 'snapshot_category_id'}
    return {**request, 'snapshot_category_batch': list(categories), 'max_requests': max_requests}


def automatic_body(limit):
    request = batch_body()
    request.pop('snapshot_category_batch')
    return request | {'snapshot_next_categories':limit}


@pytest.mark.parametrize('header_kind',['delay','http_date'])
@pytest.mark.asyncio
async def test_publisher_backoff_survives_reopen_and_blocks_new_catalog_requests(tmp_path, header_kind):
    from grocery.catalog_queue import CatalogQueue

    now = datetime.now(timezone.utc)
    expiry = now+timedelta(hours=2)
    header = '7200' if header_kind=='delay' else format_datetime(expiry,usegmt=True)
    upstream = MagnitBatchAPI(refused_status=429,retry_after=header)
    async with scan_client(tmp_path,upstream) as client:
        refused = await submit_snapshot(client,automatic_body(2))
    assert refused['retry_after'] >= expiry.timestamp()-1
    assert refused['retry_after'] == CatalogQueue(tmp_path).source_retry_after('magnit')
    assert upstream.calls == [LOCATOR,MENU,category_call(EGGS_ID)]

    reopened = MagnitBatchAPI()
    async with scan_client(tmp_path,reopened) as client:
        paused = await submit_snapshot(client,automatic_body(2))
        regular_catalog = await submit_snapshot(client,{'source':'magnit'})
    assert reopened.calls == []
    assert paused['stop_reason']==regular_catalog['stop_reason']=='source_paused'
    assert paused['retry_after']==regular_catalog['retry_after']==refused['retry_after']


def snapshot_url(ident):
    return '/api/catalog-snapshots/' + ident


def category_call(category, offset=0):
    return 'category', category, offset


@pytest.mark.asyncio
async def test_scheduled_cards_drain_exact_details_and_stop_if_menu_changes(tmp_path):
    class Publisher(MagnitBatchAPI):
        async def read(self, url, *, method='GET', **kwargs):
            path = urlsplit(url).path
            if '/goods/' in path and '/stores/' in path:
                consume()
                sku = path.split('/')[-3]
                self.calls.append(('detail',sku))
                return {'id':sku,'name':f'Молоко {sku} 500 мл','storeCode':STORE.id,'quantity':7,
                        'pageUrl':f'https://magnit.ru/product/{sku}?shopCode={STORE.id}&shopType=1&catalogType=1',
                        'gallery':[{'type':'IMAGE','url':f'https://images-foodtech.magnit.ru/fixture/{sku}.png'}],
                        'details':[native_label(('ккал',50),('белки',3),('жиры',2),('углеводы',5))]}
            return await super().read(url,method=method,**kwargs)

    pictures = []
    def serve_image(request):
        consume()
        pictures.append(request.url.path)
        scanline = b'\0\xff\xff\xff' if request.url.path.endswith('2001.png') else b'\0\x00\x00\x00'
        return httpx.Response(200,headers={'Content-Type':'image/png'},content=png(scanline))

    publisher = Publisher()
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_image)) as images:
        async with scan_client(tmp_path,publisher,http=images) as client:
            initial = await submit_snapshot(client,batch_body(MILK_ID))
            sid = initial['categories'][0]['snapshot_id']
            request = {**BODY,**next_magnit_field_job(tmp_path,STORE.model_dump()),'snapshot_detail_limit':1,
                       'snapshot_automatic_details':True,'snapshot_verify_photos':True}
            assert request['snapshot_id']==sid
            archive = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3',read_only=True)
            before = archive.pages(sid)
            first = await submit_snapshot(client,request)
            second = await submit_snapshot(client,request)
            assert first['details_attempted']==second['details_attempted']==1
            assert (await submit_snapshot(client,request))['details_attempted']==0
            assert next_magnit_field_job(tmp_path,STORE.model_dump()) is None
            assert second['snapshot']['field_coverage']['complete_card']['confirmed']==2
            assert archive.pages(sid)==before
            publisher.add_child = True
            refused = await submit_snapshot(client,request)
            assert refused['stop_reason']=='field_snapshot_no_longer_current'
    assert [call for call in publisher.calls if call[0]=='detail']==[('detail','2001'),('detail','2002')]
    assert pictures==['/fixture/2001.png','/fixture/2002.png']


@pytest.mark.asyncio
async def test_scheduled_cards_retry_only_transient_failures_after_cooldown(tmp_path):
    async with scan_client(tmp_path,MagnitBatchAPI()) as client:
        initial = await submit_snapshot(client,batch_body(MILK_ID))
    ident = initial['categories'][0]['snapshot_id']
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    clock = datetime.now(timezone.utc)
    snapshots.record_detail(ident,'2001',{'state':'card_read_failed'},clock.isoformat())
    snapshots.record_detail(ident,'2002',{'state':'card_not_found'},clock.isoformat())
    assert not scheduled_card_candidates(snapshots,ident,clock=clock)[0]
    pending, retry = scheduled_card_candidates(snapshots,ident,clock=clock+timedelta(hours=1))
    assert set(pending)==set(retry)=={'2001'}


def test_batch_categories_are_omitted_only_from_ordinary_request_fingerprints():
    ordinary = PromotionScanRequest.model_validate(BODY).model_dump(mode='json')
    batch = PromotionScanRequest.model_validate(batch_body(MILK_ID, EGGS_ID)).model_dump(mode='json')
    assert 'snapshot_category_batch' not in ordinary
    assert 'snapshot_next_categories' not in ordinary
    assert batch['snapshot_category_batch'] == [MILK_ID, EGGS_ID]
    assert PromotionScanRequest.model_validate(automatic_body(2)).model_dump()['snapshot_next_categories'] == 2
    with pytest.raises(ValueError):
        PromotionScanRequest.model_validate(batch_body(MILK_ID) | {'snapshot_next_categories':2})


@pytest.mark.asyncio
async def test_automatic_batch_uses_live_menu_and_resumes_partial_before_unread(tmp_path):
    journal = CoverageJournal(tmp_path)
    key = f'magnit:{STORE.id}'
    initial_upstream = MagnitBatchAPI()
    async with scan_client(tmp_path, initial_upstream) as client:
        initial = await submit_snapshot(client, automatic_body(1))
    assert initial['selected_category_ids'] == [EGGS_ID]
    assert initial['category_candidates']['not_read'] == 3
    partial, = initial['categories']
    assert partial['next_unread_offset'] == 40
    saved = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3', read_only=True)
    original_page = saved.page(partial['snapshot_id'], 0)
    initial_price = journal.data['branches'][key]['last_price_example']
    assert initial_price['id'] in {row['sku'] for row in original_page['rows']}
    accepted_initial, _ = saved.latest_listing(partial['snapshot_id'], initial_price['id'])
    assert initial_price['observed_at'] == accepted_initial['observed_at']

    resumed_upstream = MagnitBatchAPI()
    async with scan_client(tmp_path, resumed_upstream) as client:
        resumed = await submit_snapshot(client, automatic_body(2))
    assert resumed_upstream.calls == [LOCATOR, MENU, category_call(EGGS_ID), category_call(EGGS_ID,40),
                                     category_call(EGGS_ID), category_call(MILK_ID), category_call(MILK_ID), MENU]
    assert resumed['selected_category_ids'] == [EGGS_ID, MILK_ID]
    assert resumed['category_candidates']['resumable'] == 1
    assert resumed['status'] == 'complete'
    assert resumed['categories'][0]['snapshot_id'] == partial['snapshot_id']
    assert resumed['categories'][0]['resumed_from_offset'] == 40
    assert saved.page(partial['snapshot_id'], 0) == original_page
    updated = journal.data['branches'][key]['last_price_example']
    assert updated['id'] in {'2001', '2002'} and updated['price_rub'] == 85.0
    accepted_milk, _ = saved.latest_listing(resumed['categories'][1]['snapshot_id'], updated['id'])
    assert updated['observed_at'] == accepted_milk['observed_at']
    assert updated['price_context_method'] == 'native_store_listing'
    assert not resumed['full_assortment_verified'] and not resumed['physical_shelf_verified']


@pytest.mark.asyncio
async def test_automatic_batch_spreads_unread_leaves_and_preserves_filtered_listing_evidence(tmp_path):
    root = 4
    age_only = {category:{'id':category,'title':f'Проверочный раздел {category}'} for category in (5, 6, 7)}
    other = {'id':8,'title':'Контрольный безалкогольный раздел'}

    class Publisher(MagnitBatchAPI):
        async def read(self, url, *, method='GET', params=None, json=None, **options):
            category = ((json or {}).get('categories') or [None])[0]
            if category in (*age_only, other['id']):
                consume()
                offset = json['pagination']['offset']
                self.calls.append(category_call(category,offset))
                node = age_only.get(category) or other
                row = {'id':str(70100+category), 'name':'Контрольный товар 500 мл', 'price':9900,
                       'quantity':4, 'storeCode':STORE.id, 'catalogType':'1', 'isForAdults':category in age_only}
                return {'category':node, 'items':[row], 'pagination':{
                    **json['pagination'],'hasMore':False,'nextOffset':None,'totalCount':1}}
            result = await super().read(url,method=method,params=params,json=json,**options)
            if urlsplit(url).path == f'/webgate/v3/categories/store/{STORE.id}':
                result['items'].append({'id':root,'name':'Проверочная ветка','catalogType':'1','children':[
                    {'id':row['id'],'name':row['title'],'catalogType':'1'} for row in (*age_only.values(),other)]})
            return result

    async with scan_client(tmp_path,Publisher()) as client:
        initial = await submit_snapshot(client,automatic_body(3) | {'max_pages':2})
    assert initial['selected_category_ids'] == [5, EGGS_ID, 6]
    assert initial['menu_reconfirmed'] and initial['pending_category_ids'] == [5, 6]
    for row in initial['categories'][::2]:
        assert row['state'] == 'unresolved' and row['stop_reason'] == 'variants_excluded_by_age_filter'
        assert row['excluded_adult_skus'] == row['source_expected_count'] == 1
    archive = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3',read_only=True)
    pages = {row['snapshot_id']:archive.pages(row['snapshot_id']) for row in initial['categories']}
    followup = Publisher()
    async with scan_client(tmp_path,followup) as client:
        next_batch = await submit_snapshot(client,automatic_body(3) | {'max_pages':2})
        tree = (await client.get(f'/api/catalog-tree-coverage/magnit/{STORE.id}')).raise_for_status().json()
    assert next_batch['selected_category_ids'] == [MILK_ID, 7, 8]
    assert not any(call in followup.calls for call in (category_call(5), category_call(6)))
    assert any(row['category_id']==8 and row['state']=='read' for row in next_batch['categories'])
    for node in tree['categories']:
        if node['id'] in age_only:
            assert node['state'] == 'partial' and node['listing_gap'] == 'variants_excluded_by_age_filter'
            assert node['excluded_adult_skus'] == 1 and node['field_coverage']['complete_card']['confirmed'] == 0
    assert tree['category_counts']['declared_count_matched'] == 3
    assert not tree['full_assortment_verified'] and not tree['physical_shelf_verified']
    assert all(archive.pages(ident)==saved for ident,saved in pages.items())


@pytest.mark.asyncio
async def test_automatic_batch_refreshes_one_expired_listing_and_also_reads_a_new_category(tmp_path, monkeypatch):
    from grocery import magnit_category_batch

    async with scan_client(tmp_path, MagnitBatchAPI()) as client:
        initial = await submit_snapshot(client,batch_body(MILK_ID))
    old, = initial['categories']
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3',read_only=True)
    original_page = snapshots.page(old['snapshot_id'],0)
    evidence_age = magnit_category_batch.evidence_age
    monkeypatch.setattr(magnit_category_batch,'evidence_age',
                        lambda stamp: 86401 if stamp==old['first_observed_at'] else evidence_age(stamp))

    class Publisher(MagnitBatchAPI):
        async def read(self, url, *, method='GET', params=None, json=None, **options):
            page = await super().read(url,method=method,params=params,json=json,**options)
            if json and json.get('categories')==[MILK_ID]:
                for row in page['items']:
                    row['price'] = 9200
            return page

    async with scan_client(tmp_path,Publisher()) as client:
        refreshed = await submit_snapshot(client,automatic_body(2) | {'max_pages':2})
    assert refreshed['selected_category_ids']==[MILK_ID,EGGS_ID]
    assert refreshed['category_candidates']['refreshable']==1
    updated, new_category = refreshed['categories']
    assert updated['state']=='read' and updated['refresh_of_snapshot_id']==old['snapshot_id']
    assert updated['snapshot_id']!=old['snapshot_id'] and new_category['category_id']==EGGS_ID
    assert snapshots.page(old['snapshot_id'],0)==original_page
    assert snapshots.page(updated['snapshot_id'],0)!=original_page
    assert refreshed['menu_reconfirmed']


@pytest.mark.parametrize('max_requests',[6,12])
@pytest.mark.asyncio
async def test_batch_rechecks_unchanged_sections_after_menu_change_and_continues_discovery(tmp_path,max_requests):
    async with scan_client(tmp_path, MagnitBatchAPI()) as client:
        initial = await submit_snapshot(client,batch_body(EGGS_ID,MILK_ID) | {'max_pages':2})
    eggs, milk = initial['categories']
    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3',read_only=True)
    old_eggs = snapshots.pages(eggs['snapshot_id'])
    old_milk = snapshots.pages(milk['snapshot_id'])

    class RenamedMenu(MagnitBatchAPI):
        async def read(self, url, *, method='GET', params=None, json=None, **options):
            if urlsplit(url).path == f'/webgate/v3/categories/store/{STORE.id}':
                self.calls.append(MENU)
                self.rename_milk = True
                return await MagnitCategoryAPI.read(self,url,method=method,params=params,json=json,**options)
            page = await super().read(url,method=method,params=params,json=json,**options)
            if json and json.get('categories')==[MILK_ID]:
                page['category'] = dict(MILK,title='Молоко питьевое')
            return page

    publisher = RenamedMenu()
    async with scan_client(tmp_path,publisher) as client:
        result = await submit_snapshot(client,automatic_body(2) | {'max_pages':2,'max_requests':max_requests})
    assert result['menu_reconfirmed']
    assert result['menu_sha256'] != initial['menu_sha256']
    assert result['selected_category_ids']==[MILK_ID,EGGS_ID]
    assert result['category_candidates']['recheck_previous_menu']==1
    assert publisher.calls[:4] == [LOCATOR,MENU,category_call(MILK_ID),category_call(MILK_ID)]
    discovered, reread = result['categories']
    assert discovered['state']=='read' and 'rechecked_from_snapshot_id' not in discovered
    assert reread['rechecked_from_snapshot_id']==eggs['snapshot_id']
    assert reread['snapshot_id']!=eggs['snapshot_id']
    prefix = snapshots.pages(reread['snapshot_id'])

    resumed_publisher = RenamedMenu()
    async with scan_client(tmp_path,resumed_publisher) as client:
        followup = await submit_snapshot(client,automatic_body(1) | {'max_pages':2})
    if max_requests==6:
        assert result['status']=='partial' and result['stop_reason']=='budget'
        assert result['pending_category_ids']==[EGGS_ID] and reread['next_unread_offset']==40
        assert result['request_budget']['used']==6 and publisher.calls[-1]==MENU
        pages = snapshots.pages(reread['snapshot_id'])
        assert [page['offset'] for page in prefix]==[0] and pages[:1]==prefix
        assert [page['offset'] for page in pages]==[0,40]
        resumed, = followup['categories']
        assert resumed['state']=='read' and resumed['resumed_from_offset']==40
        assert resumed['snapshot_id']==reread['snapshot_id']
        assert category_call(MILK_ID) not in resumed_publisher.calls
    else:
        assert result['status']=='complete' and reread['state']=='read'
        assert followup['selected_category_ids']==[DAIRY_ID]
    assert snapshots.pages(eggs['snapshot_id'])==old_eggs
    assert snapshots.pages(milk['snapshot_id'])==old_milk


def test_recheck_reserves_space_for_unread_sections():
    from grocery.magnit_category_batch import select_categories

    nodes = {index:{'child_ids':[], 'path':[{'id':index}]} for index in range(1,5)}
    saved = {index:f'archived-{index}' for index in range(1,4)}
    selected, counts, _ = select_categories(nodes,{}, {},'price',3,previous_menu=saved)
    assert selected==[4,1,2] and counts['recheck_previous_menu']==3
    selected, _, _ = select_categories(nodes,{}, {},'price',1,previous_menu=saved)
    assert selected==[4]
    selected, _, _ = select_categories({1:nodes[1]}, {}, {},'price',1,previous_menu=saved)
    assert selected==[1]


def test_discovery_rotates_menu_branches_using_saved_checkpoint_dates():
    from grocery.magnit_category_batch import select_categories

    nodes = {category:{'child_ids':[], 'path':[{'id':root}]} for root in range(1,7)
             for category in (root*10+1,root*10+2)}
    selected, _, _ = select_categories(nodes, {}, {}, 'price', 4)
    assert selected == [11,21,31,41]
    seen_at = datetime.now(timezone.utc).isoformat()
    checkpoint = {'id':'first','start':seen_at,'end':seen_at,'first_observed_at':seen_at,
                  'category_listing':{'declared_count_matched':True,'head_variants_rechecked':True}}
    saved = {category:checkpoint.copy() for category in selected}
    after_reopen, _, _ = select_categories(nodes, saved, {}, 'price', 4)
    assert after_reopen == [51,61,12,22]


def test_refresh_selection_uses_the_newer_sort_and_preserves_a_partly_refreshed_listing():
    from grocery.magnit_category_batch import select_categories

    clock = datetime.now(timezone.utc)
    old = (clock-timedelta(hours=25)).isoformat()
    recent = (clock-timedelta(minutes=2)).isoformat()
    verified = {'declared_count_matched':True,'head_variants_rechecked':True}
    old_price = {'id':'old','start':old,'end':old,'first_observed_at':old,'category_listing':verified}
    new_popularity = {'id':'new','start':recent,'end':recent,'first_observed_at':recent,'category_listing':verified}
    nodes = {MILK_ID:{'child_ids':[], 'path':[{'id':MILK_ID}]}}
    selected, counts, _ = select_categories(nodes,{MILK_ID:old_price},{MILK_ID:new_popularity},'price',2)
    assert selected==[] and counts['already_read']==1

    partial = {'id':'partial','start':recent,'end':recent,'sort':SORT,'next_unread_offset':40}
    selected, counts, plans = select_categories(nodes,{MILK_ID:partial},{MILK_ID:old_price},'price',2)
    assert selected==[MILK_ID] and counts['resumable']==1
    assert plans[MILK_ID][0]['id']=='partial'


@pytest.mark.parametrize('scenario',['batch','changed_menu','single','changed_head','whole_catalog'])
@pytest.mark.asyncio
async def test_saved_card_reuse_requires_valid_listing_windows(tmp_path, scenario):
    source = 'magnit'
    channel = 'magnit_in_store'
    sku = '2001'
    name = f'Молоко {sku} 500 мл'
    image_path = f'/plain/s3://img-dostavka/catalog/pim/goods/{sku}/image/'+('c'*32)+'.jpeg@webp'
    cdn = 'https://images-foodtech.magnit.ru/'
    image_url = cdn+('A'*43)+'/rs:fit:1600:1600'+image_path
    small_url = cdn+('B'*43)+'/rs:fit:400:400'+image_path
    store = STORE.model_dump()

    class Publisher(MagnitBatchAPI):
        async def read(self, url, *, method='GET', params=None, json=None, **kwargs):
            if scenario=='whole_catalog' and urlsplit(url).path=='/webgate/v2/goods/search':
                assert not json.get('categories')
                json = json | {'categories':[MILK_ID]}
            page = await super().read(url,method=method,params=params,json=json,**kwargs)
            if json and json.get('categories')==[MILK_ID]:
                page['items'][0]['gallery'] = [{'type':'IMAGE','url':small_url}]
                if scenario=='changed_head' and self.calls.count(category_call(MILK_ID))==2:
                    page['items'][1]['name'] = 'Молоко 2002 450 мл'
            return page

    snapshots = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    donor = snapshots.start(source,store,channel,SORT,40,scope=CATEGORY_SCOPE,
                            category={**DAIRY,'path':[DAIRY],'child_ids':[EGGS_ID,MILK_ID]})
    clock = datetime.now(timezone.utc)-timedelta(minutes=1)
    observed_at = clock.isoformat()
    detail_at = (clock+timedelta(seconds=1)).isoformat()
    snapshots.record(donor,store=store,channel=channel,offset=0,total=1,next_offset=None,
                     rows=[{'sku':sku,'name':name,'price_state':'unpriced','availability':'unknown',
                            'offer':None}],observed_at=observed_at,category_echo=DAIRY)
    snapshots.record_detail(donor,sku,{
        'state':'verified','verified_name':name,
        'source_url':f'https://magnit.ru/webgate/v2/goods/{sku}/stores/{STORE.id}?storetype=1&catalogtype=1',
        'nutrition':{'basis':'100ml','kcal':50,'protein':3,'fat':2,'carbs':5},
        'photo_gallery':{'urls':[image_url],'observed_at':detail_at},
        'photo_observation':{'url':image_url,'mime':'image/webp','state':'working',
                             'checked_at':detail_at,'sha256':sha256(WEBP).hexdigest()},
    },detail_at)
    publisher = Publisher(replace_menu=scenario=='changed_menu')
    async with scan_client(tmp_path,publisher) as client:
        if scenario in {'batch','changed_menu'}:
            batch = await submit_snapshot(client,automatic_body(2)|{'max_pages':2})
            milk = next(row for row in batch['categories'] if row['category_id']==MILK_ID)
            sid = milk['snapshot_id']
            assert batch['menu_reconfirmed'] == (scenario=='batch')
            assert publisher.calls[-1]==MENU
        elif scenario=='whole_catalog':
            body = {key:value for key,value in BODY.items() if key!='snapshot_category_id'}
            job = await submit_snapshot(client,body)
            sid = job['snapshot']['id']
            assert publisher.calls==[LOCATOR,category_call(MILK_ID)]
            assert job['snapshot']['reached_tail'] and not job['snapshot']['published_catalog_complete']
            assert job['snapshot']['snapshot_decision']['reason']=='source_revision_missing'
        else:
            job = await submit_snapshot(client,BODY|{'snapshot_category_id':MILK_ID})
            sid = job['snapshot']['id']
            assert publisher.calls==[LOCATOR,MENU,category_call(MILK_ID),category_call(MILK_ID)]
            assert job['snapshot']['category_listing']['head_variants_rechecked'] == (scenario=='single')
            assert job['stop_reason']==('snapshot_boundary_changed' if scenario=='changed_head' else None)
        manifest = (await client.get(snapshot_url(sid))).raise_for_status().json()
        trace = (await client.get(snapshot_url(sid),params={'sku':sku})).raise_for_status().json()
        if scenario in {'single','changed_head','whole_catalog'}:
            assert manifest['field_coverage']==job['snapshot']['field_coverage']
    assert snapshots.details(sid)=={}
    assert manifest['field_coverage']['price']['confirmed']==(0 if scenario=='changed_head' else 2)
    reused = scenario in {'batch','single','whole_catalog'}
    assert manifest['field_coverage']['complete_card']['confirmed']==int(reused)
    if not reused:
        assert 'reused_variant_evidence' not in trace
    else:
        inherited = trace['reused_variant_evidence']
        assert inherited['automatic_donor_snapshot_ids']==[donor]
        assert inherited['photo']['checked_at']==inherited['nutrition']['observed_at']==detail_at


@pytest.mark.asyncio
async def test_automatic_batch_moves_past_a_rejected_first_window_without_counting_it(tmp_path):
    initial_upstream = MagnitBatchAPI(bad_first_eggs=True)
    async with scan_client(tmp_path, initial_upstream) as client:
        failed = await submit_snapshot(client, automatic_body(2))
    assert failed['stop_reason'] == 'catalog_schema_invalid'
    assert failed['categories'][0]['state'] == 'unresolved'
    assert failed['categories'][0]['observed_unique_skus'] == 0

    next_upstream = MagnitBatchAPI(bad_first_eggs=True)
    async with scan_client(tmp_path, next_upstream) as client:
        continued = await submit_snapshot(client, automatic_body(2))
        idle = await submit_snapshot(client, automatic_body(2))
        tree = (await client.get(f'/api/catalog-tree-coverage/magnit/{STORE.id}')).raise_for_status().json()
    assert continued['selected_category_ids'] == [MILK_ID, DAIRY_ID]
    assert continued['category_candidates']['unresolved'] == 1
    assert category_call(EGGS_ID) not in next_upstream.calls
    assert idle['selected_category_ids'] == []
    assert idle['stop_reason'] == 'category_gaps_require_review'
    assert idle['status'] == 'partial'
    assert tree['category_counts'] == {'total':3,'read':2,'partial':0,'not_read':1,'declared_count_matched':2}
    assert next(row for row in tree['categories'] if row['id'] == EGGS_ID)['snapshot_id'] is None


@pytest.mark.parametrize('both_unstable',[False,True])
@pytest.mark.asyncio
async def test_automatic_batch_recovers_an_unstable_order_without_blocking_next_sections(tmp_path,both_unstable):
    class Publisher(MagnitBatchAPI):
        async def read(self, url, *, method='GET', params=None, json=None, **kwargs):
            if not json or json.get('categories')!=[EGGS_ID]:
                return await super().read(url,method=method,params=params,json=json,**kwargs)
            consume()
            ordering = json['sort']['type']
            probe = ('eggs',ordering)
            self.calls.append(probe)
            assert json['storeCode']==STORE.id and json['catalogType']=='1'
            assert json['pagination']['offset']==0
            items = [{'id':sku,'name':f'Яйца {sku} 10 шт','price':12000,
                      'quantity':3,'storeCode':STORE.id,'catalogType':'1'} for sku in ('101','102')]
            if (ordering=='price' or both_unstable) and self.calls.count(probe)==2:
                items.reverse()
            return {'category':EGGS,'items':items,'pagination':{
                **json['pagination'],'hasMore':False,'nextOffset':None,'totalCount':2}}

    original = Publisher()
    async with scan_client(tmp_path,original) as client:
        first = await submit_snapshot(client,automatic_body(2))
        refused, milk = first['categories']
        rejected = (await client.get(snapshot_url(refused['snapshot_id']))).raise_for_status().json()
    assert first['menu_reconfirmed']
    assert first['status']=='partial' and first['pending_category_ids']==[EGGS_ID]
    assert refused['state']=='unresolved' and refused['alternate_sort_pending']=='popularity'
    assert rejected['snapshot_decision']['reason']=='snapshot_boundary_changed'
    assert rejected['pages']==0 and milk['state']=='read'
    assert original.calls==[LOCATOR,MENU,('eggs','price'),('eggs','price'),
                            category_call(MILK_ID),category_call(MILK_ID),MENU]

    reopened = Publisher()
    async with scan_client(tmp_path,reopened) as client:
        second = await submit_snapshot(client,automatic_body(2))
        recovered, dairy = second['categories']
        followup = await submit_snapshot(client,automatic_body(2))
        assert (await client.get(snapshot_url(refused['snapshot_id']))).raise_for_status().json()['snapshot_decision']==rejected['snapshot_decision']
        tree = (await client.get(f'/api/catalog-tree-coverage/magnit/{STORE.id}')).raise_for_status().json()
    assert reopened.calls==[LOCATOR,MENU,('eggs','popularity'),('eggs','popularity'),
                            category_call(DAIRY_ID),category_call(DAIRY_ID),MENU,LOCATOR,MENU,MENU]
    assert second['category_candidates']['recoverable']==1
    assert second['menu_reconfirmed'] and dairy['state']=='read'
    assert recovered['sort']=='popularity' and recovered['snapshot_id']!=refused['snapshot_id']
    assert recovered['retry_of_snapshot_id']==refused['snapshot_id']
    assert 'alternate_sort_pending' not in recovered
    assert followup['selected_category_ids']==[]
    assert tree['category_counts']['declared_count_matched']==(2 if both_unstable else 3)
    if both_unstable:
        assert recovered['state']=='unresolved'
        assert followup['stop_reason']=='category_gaps_require_review'
    else:
        assert recovered['state']=='read' and followup['status']=='complete'
        assert followup['category_candidates']['already_read']==3


@pytest.mark.asyncio
async def test_batch_reopens_same_partial_snapshot_and_skips_a_completed_category(tmp_path):
    first = MagnitBatchAPI()
    request = batch_body(MILK_ID, EGGS_ID)
    async with scan_client(tmp_path, first) as client:
        initial = await submit_snapshot(client, request)
        milk, eggs = initial['categories']
        milk_before = (await client.get(snapshot_url(milk['snapshot_id']))).raise_for_status().json()
        eggs_before = (await client.get(snapshot_url(eggs['snapshot_id']))).raise_for_status().json()

    assert first.calls == [LOCATOR, MENU, category_call(MILK_ID), category_call(MILK_ID),
                           category_call(EGGS_ID), MENU]
    assert initial['request_budget']['used'] == 6
    assert initial['status'] == 'partial'
    assert initial['menu_reconfirmed']
    assert initial['pending_category_ids'] == [EGGS_ID]
    assert milk['state'] == 'read' and milk['observed_unique_skus'] == 2
    assert eggs['state'] == 'partial' and eggs['next_unread_offset'] == 40
    assert eggs_before['unique_skus'] == 40

    saved = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3', read_only=True)
    original_egg_page = saved.page(eggs['snapshot_id'], 0)
    reopened = MagnitBatchAPI()
    reopened.resumed = True
    async with scan_client(tmp_path, reopened) as client:
        continued = await submit_snapshot(client, request)
        milk_after = (await client.get(snapshot_url(milk['snapshot_id']))).raise_for_status().json()
        eggs_after = (await client.get(snapshot_url(eggs['snapshot_id']))).raise_for_status().json()

    assert reopened.calls == [LOCATOR, MENU, category_call(EGGS_ID), category_call(EGGS_ID, 40),
                              category_call(EGGS_ID), MENU]
    assert continued['request_budget']['used'] == 6
    assert continued['status'] == 'complete'
    assert continued['pending_category_ids'] == []
    assert continued['menu_reconfirmed']
    assert continued['menu_sha256'] == initial['menu_sha256']
    assert continued['menu_first_observed_at'] == initial['menu_first_observed_at']
    assert continued['full_assortment_verified'] is False
    assert continued['physical_shelf_verified'] is False
    reused, resumed = continued['categories']
    assert reused['state'] == 'already_read' and reused['snapshot_id'] == milk['snapshot_id']
    assert resumed['state'] == 'read' and resumed['snapshot_id'] == eggs['snapshot_id']
    assert resumed['resumed_from_offset'] == 40 and resumed['observed_unique_skus'] == 41
    assert milk_after['first_observed_at'] == milk_before['first_observed_at']
    assert milk_after['pages'] == milk_before['pages']
    assert eggs_after['pages'] == 2
    assert saved.page(eggs['snapshot_id'], 0) == original_egg_page
    assert eggs_after['category_listing']['head_variants_rechecked']


@pytest.mark.asyncio
async def test_batch_leaves_a_short_terminal_listing_unresolved_and_continues_other_categories(tmp_path):
    request = batch_body(EGGS_ID, MILK_ID, max_requests=6)
    first = MagnitBatchAPI(short_tail=True)
    async with scan_client(tmp_path, first) as client:
        initial = await submit_snapshot(client, request)
        incomplete, = initial['categories']
        saved = (await client.get(snapshot_url(incomplete['snapshot_id']))).raise_for_status().json()

    assert first.calls == [LOCATOR, MENU, category_call(EGGS_ID), category_call(EGGS_ID),
                           category_call(EGGS_ID, 1), MENU]
    assert initial['pending_category_ids'] == [EGGS_ID, MILK_ID]
    assert incomplete['state'] == 'unresolved'
    assert incomplete['stop_reason'] == 'snapshot_listing_incomplete'
    assert incomplete['next_unread_offset'] is None
    assert saved['reached_tail'] and not saved['category_listing']['declared_count_matched']
    assert (saved['unique_skus'], saved['reported_total']) == (4, 5)

    reopened = MagnitBatchAPI(short_tail=True)
    async with scan_client(tmp_path, reopened) as client:
        continued = await submit_snapshot(client, request)

    assert reopened.calls == [LOCATOR, MENU, category_call(MILK_ID), category_call(MILK_ID), MENU]
    assert continued['menu_reconfirmed']
    assert continued['status'] == 'partial'
    assert continued['pending_category_ids'] == [EGGS_ID]
    unresolved, milk = continued['categories']
    assert unresolved == incomplete
    assert milk['category_id'] == MILK_ID and milk['state'] == 'read'


@pytest.mark.parametrize(
    'limit,listing_calls,pending',
    [(4, [category_call(MILK_ID)], [MILK_ID, EGGS_ID]),
     (5, [category_call(MILK_ID), category_call(MILK_ID)], [EGGS_ID])],
)
@pytest.mark.asyncio
async def test_batch_reserves_the_last_request_for_the_menu(tmp_path, limit, listing_calls, pending):
    upstream = MagnitBatchAPI()
    async with scan_client(tmp_path, upstream) as client:
        result = await submit_snapshot(client, batch_body(MILK_ID, EGGS_ID, max_requests=limit))

    assert upstream.calls == [LOCATOR, MENU, *listing_calls, MENU]
    assert result['status'] == 'partial'
    assert result['stop_reason'] == 'budget'
    assert result['request_budget']['used'] == limit
    assert result['menu_reconfirmed']
    assert result['pending_category_ids'] == pending


@pytest.mark.asyncio
async def test_batch_preserves_old_snapshots_as_pending_after_a_menu_replacement(tmp_path):
    upstream = MagnitBatchAPI(replace_menu=True)
    async with scan_client(tmp_path, upstream) as client:
        result = await submit_snapshot(client, batch_body(MILK_ID, EGGS_ID))
        old = [(await client.get(snapshot_url(row['snapshot_id']))).raise_for_status().json()
               for row in result['categories']]
        tree = (await client.get(f'/api/catalog-tree-coverage/magnit/{STORE.id}')).raise_for_status().json()

    assert upstream.calls == [LOCATOR, MENU, category_call(MILK_ID), category_call(MILK_ID),
                              category_call(EGGS_ID), MENU]
    assert result['status'] == 'partial'
    assert result['stop_reason'] == 'catalog_tree_changed'
    assert result['pending_category_ids'] == [MILK_ID, EGGS_ID]
    assert result['menu_reconfirmed'] is False
    assert [row['menu_sha256'] for row in old] == [result['menu_sha256']] * 2
    assert [row['unique_skus'] for row in old] == [2, 40]
    assert all(row['state'] == 'not_read' for row in tree['categories'])
    assert tree['menu_sha256'] != result['menu_sha256']


@pytest.mark.asyncio
async def test_absent_category_stops_batch_before_reading_any_listings(tmp_path):
    upstream = MagnitBatchAPI()
    unknown = 99999
    async with scan_client(tmp_path, upstream) as client:
        result = await submit_snapshot(client, batch_body(MILK_ID, unknown))

    assert upstream.calls == [LOCATOR, MENU]
    assert result['status'] == 'partial'
    assert result['stop_reason'] == 'category_not_in_current_menu'
    assert result['missing_category_ids'] == [unknown]
    assert result['categories'] == []
    assert result['pending_category_ids'] == [MILK_ID, unknown]


@pytest.mark.parametrize('status_code', [403, 429])
@pytest.mark.asyncio
async def test_batch_access_refusal_stops_before_later_categories(tmp_path, status_code):
    upstream = MagnitBatchAPI(refused_status=status_code)
    async with scan_client(tmp_path, upstream) as client:
        result = await submit_snapshot(client, batch_body(MILK_ID, EGGS_ID, DAIRY_ID))
        milk, denied = result['categories']
        saved = (await client.get(snapshot_url(milk['snapshot_id']))).raise_for_status().json()

    assert upstream.calls == [LOCATOR, MENU, category_call(MILK_ID), category_call(MILK_ID),
                              category_call(EGGS_ID)]
    assert result['status'] == 'partial'
    assert result['stop_reason'] == 'HTTPStatusError'
    assert result['menu_reconfirmed'] is False
    assert result['pending_category_ids'] == [EGGS_ID, DAIRY_ID]
    assert milk['state'] == 'read' and denied['state'] == 'partial'
    assert saved['category_listing']['declared_count_matched']
    assert saved['unique_skus'] == 2
