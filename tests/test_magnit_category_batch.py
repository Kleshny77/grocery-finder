from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from grocery.budget import consume
from grocery.deep_catalog import CatalogSnapshots
from grocery.magnit_scan import SORT
from grocery.promotion_scan import PromotionScanRequest
from tests.test_magnit_category_snapshot import (
    BODY,
    DAIRY,
    EGGS,
    MILK,
    STORE,
    MagnitCategoryAPI,
    scan_client,
    submit_snapshot,
)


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
    initial_upstream = MagnitBatchAPI()
    async with scan_client(tmp_path, initial_upstream) as client:
        initial = await submit_snapshot(client, automatic_body(1))
    assert initial['selected_category_ids'] == [EGGS_ID]
    assert initial['category_candidates']['not_read'] == 3
    partial, = initial['categories']
    assert partial['next_unread_offset'] == 40
    saved = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3', read_only=True)
    original_page = saved.page(partial['snapshot_id'], 0)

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
    assert not resumed['full_assortment_verified'] and not resumed['physical_shelf_verified']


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
