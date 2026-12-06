from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_progress import CatalogProgress
from grocery.catalog_category_audit import CatalogCategoryAuditRequest
from grocery.catalog_category_fields import link_category_fields, snapshot_field_evidence
from grocery.deep_catalog import (CATEGORY_SCOPE, CatalogSnapshots, listing_variant_fingerprint,
                                  ordered_listing_variants)
from grocery.promotion_scan import install
from tests.test_product_media import png


CLOCK = datetime(2026, 12, 4, tzinfo=timezone.utc)
STORE = {'id': '500', 'name': 'Магнит', 'address': 'Москва, Тестовая улица, 9',
         'latitude': 55.8, 'longitude': 37.75}
OTHER_STORE = {**STORE, 'id': '501', 'address': 'Москва, Тестовая улица, 11', 'latitude': 55.801}
PARENT = {'id': 63963, 'title': 'Молочный прилавок'}
EGGS = {'id': 64047, 'title': 'Яйца'}
MILK = {'id': 64048, 'title': 'Молоко'}


def stamp(seconds):
    return (CLOCK + timedelta(seconds=seconds)).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'expected_status', 'expected_reason'), [
    ('matched', 'matched', None),
    ('assorted_variant', 'matched', None),
    ('missing_one_child', 'inconclusive', 'missing_child_snapshots'),
    ('missing_all_children', 'inconclusive', 'missing_child_snapshots'),
    ('parent_changed', 'inconclusive', 'parent_changed'),
    ('children_differ', 'different', 'category_membership_mismatch'),
    ('variant_differs', 'different', 'category_membership_mismatch'),
    ('early_child', 'inconclusive', 'snapshots_outside_observation_window'),
    ('short_child', 'inconclusive', 'snapshot_listing_incomplete'),
    ('foreign_store', None, None),
    ('other_menu', None, None),
    ('other_menu_epoch', None, None),
])
async def test_magnit_category_audit_compares_bracketed_child_union(tmp_path, monkeypatch, case,
                                                                 expected_status, expected_reason):
    path = CatalogProgress(tmp_path).path
    snapshots = CatalogSnapshots(path)

    def save(node, skus, started, store=STORE):
        monkeypatch.setattr('grocery.deep_catalog.now', lambda: stamp(started))
        category = {**node, 'path': [PARENT] if node == PARENT else [PARENT, node],
                    'child_ids': [EGGS['id'], MILK['id']] if node == PARENT else []}
        menu = {}
        if case == 'other_menu':
            menu['menu_sha256'] = 'a' * 64 if node == MILK else 'b' * 64
        elif case == 'other_menu_epoch':
            menu = {'menu_sha256':'a' * 64, 'menu_observed_at':stamp(started),
                    'menu_first_observed_at':stamp(39 if node == MILK else -1)}
        ident = snapshots.start('magnit', store, 'magnit_in_store', {}, 40, scope=CATEGORY_SCOPE,
                                category=category, **menu)
        rows = [{'sku': sku, 'name': f'Товар {sku} 200 г', 'offer': None, 'price_state': 'price_missing'} for sku in skus]
        if case == 'assorted_variant':
            for row in rows:
                if row['sku'] == '1002':
                    row['name'] = 'Яйца С1 в ассортименте 10 шт'
        if case == 'variant_differs' and node == MILK:
            rows[-1]['name'] = f'Товар {rows[-1]["sku"]} 300 г'
        replay = {'category_id': node['id'], 'total': len(skus), 'ordered_sku_ids': skus,
                  'observed_at': stamp(started + 2)}
        total = len(skus)
        if case == 'short_child' and node == EGGS:
            total += 1
            replay = None
        assert snapshots.record(ident, store=store, channel='magnit_in_store', offset=0, total=total,
                                next_offset=None, rows=rows, observed_at=stamp(started + 1),
                                category_echo=node, category_head_replay=replay)
        return ident

    parent_start = save(PARENT, ['1001', '1002', '1003'], 0)
    eggs = save(EGGS, ['1001', '1002'], -40 if case == 'early_child' else 20,
                store=OTHER_STORE if case == 'foreign_store' else STORE)
    milk = save(MILK, ['1002', '1004' if case == 'children_differ' else '1003'], 40)
    parent_end = save(PARENT, ['1001', '1002', '1004' if case == 'parent_changed' else '1003'], 60)
    children = {'missing_all_children': [], 'missing_one_child': [eggs]}.get(case, [eggs, milk])

    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    before = path.read_bytes()
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            response = await client.post('/api/catalog-category-audits', json={
                'parent_start': parent_start, 'parent_end': parent_end, 'children': children,
            })
    finally:
        await jobs.close()
    assert path.read_bytes() == before

    if case in {'foreign_store', 'other_menu', 'other_menu_epoch'}:
        assert response.status_code == 422
        return

    result = response.raise_for_status().json()
    assert result['status'] == expected_status and result.get('reason') == expected_reason
    assert result['published_catalog_complete'] is False and result['shelf_assortment_complete'] is False
    if expected_status in {'matched', 'different'}:
        comparison = result['comparison']
        assert comparison['parent_unique_skus'] == comparison['child_unique_skus'] == 3
        assert comparison['skus_in_multiple_children'] == 1
        assert comparison['parent_only_count'] == comparison['child_only_count'] == int(expected_status == 'different')
        expected_variants = 2 if case == 'assorted_variant' else 3
        assert comparison['parent_unique_variants'] == comparison['child_unique_variants'] == expected_variants
        assert comparison['parent_unresolved_variant_skus'] == comparison['child_unresolved_variant_skus'] == 3 - expected_variants


def test_parent_link_preserves_independent_evidence_only_for_unchecked_products(monkeypatch):
    rows = {sku: {'sku': sku} for sku in ('1001', '1002', '1003')}
    parent_fields = {'1001': {'exact_name': {'value': 'Товар 1001 200 г'}}}
    old_fields = {'1002': {'exact_name': {'value': 'Товар 1002 200 г'}}}
    monkeypatch.setattr('grocery.catalog_category_fields.reused_category_fields',
                        lambda *_: ('parent', parent_fields, {'1001', '1003'}))
    monkeypatch.setattr('grocery.magnit_listing_fields.reused_listing_fields', lambda *_: (None, {}))

    def automatic(snapshots, ident, context, candidates, details, clock):
        assert candidates == {'1002': rows['1002']}
        return {'automatic_donor_snapshot_ids': ['older']}, old_fields

    monkeypatch.setattr('grocery.magnit_listing_fields.automatic_listing_fields', automatic)
    provenance, fields = snapshot_field_evidence(None, 'child', {}, rows, {}, CLOCK)
    assert provenance == {'parent_snapshot_id': 'parent', 'automatic_donor_snapshot_ids': ['older']}
    assert fields == parent_fields | old_fields


YOGURT_SKU = '1003'
YOGURT_NAME = 'Йогурт натуральный 160 г'
PARENT_DETAIL_URL = f"https://magnit.ru/webgate/v2/goods/{YOGURT_SKU}/stores/{STORE['id']}?storetype=1&catalogtype=1"
NUTRITION = {'basis': '100g', 'kcal': 66, 'protein': 5.2, 'fat': 3, 'carbs': 4.5}
PARENT_DETAIL_AT = stamp(65)
PARENT_GALLERY_AT = stamp(68)
PARENT_PHOTO = {
    'url': 'https://images-foodtech.magnit.ru/fixture/1003.png', 'mime': 'image/png',
    'sha256': sha256(png()).hexdigest(), 'checked_at': stamp(66), 'state': 'working',
}
REUSED_FIELDS = {'exact_name', 'nutrition', 'working_photo'}


def saved_category_field_evidence(tmp_path, monkeypatch, case='matched'):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = CLOCK + timedelta(seconds=100)
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr('grocery.deep_catalog.datetime', FixedClock)
    snapshots = CatalogSnapshots(CatalogProgress(tmp_path).path)

    def save(node, products, started, store=STORE):
        monkeypatch.setattr('grocery.deep_catalog.now', lambda: stamp(started))
        category = {**node, 'path': [PARENT] if node == PARENT else [PARENT, node],
                    'child_ids': [EGGS['id'], MILK['id']] if node == PARENT else []}
        ident = snapshots.start('magnit', store, 'magnit_in_store', {}, 40, scope=CATEGORY_SCOPE, category=category)
        observed_at = stamp(started+1)
        rows = [
            {'sku': sku, 'name': name, 'price_state': 'priced',
             'availability': 'unavailable' if node == MILK else 'available',
             'stock_observed_at': observed_at,
             'offer': {'id': sku, 'name': name, 'source': 'magnit', 'sales_channel': 'magnit_in_store',
                       'store': store, 'store_context_verified': True,
                       'price_rub': 49.99 if node == MILK else 219.99, 'observed_at': observed_at}}
            for sku, name in products
        ]
        for row in rows:
            if row['sku'] == YOGURT_SKU:
                gtin = '4600000000015' if case == 'gtin_differs' and node == MILK else '4600000000008'
                row['offer'].update(gtin=gtin, gtin_verified=True)
        replay = {'category_id': node['id'], 'total': len(rows), 'ordered_sku_ids': [row['sku'] for row in rows],
                  'observed_at': stamp(started+2)}
        if case != 'missing_variant_replay' or node != MILK:
            replay['ordered_variants_sha256'] = listing_variant_fingerprint(ordered_listing_variants(rows))
        assert snapshots.record(ident, store=store, channel='magnit_in_store', offset=0, total=len(rows),
                                next_offset=None, rows=rows, observed_at=observed_at,
                                category_echo=node, category_head_replay=replay)
        return ident

    eggs_product = ('1001', 'Яйца С1 10 шт')
    yogurt = (YOGURT_SKU, YOGURT_NAME)
    parent_start = save(PARENT, [eggs_product, yogurt], 0)
    eggs = save(EGGS, [eggs_product], 20)
    milk_yogurt = (YOGURT_SKU, 'Йогурт натуральный 260 г') if case == 'variant_differs' else yogurt
    milk = save(MILK, [milk_yogurt], -40 if case == 'outside_window' else 40,
                OTHER_STORE if case == 'other_branch' else STORE)
    parent_end = save(PARENT, [eggs_product, yogurt], 60)
    snapshots.record_detail(parent_end, YOGURT_SKU, {
        'state': 'verified', 'verified_name': YOGURT_NAME, 'nutrition': NUTRITION,
        'source_url': PARENT_DETAIL_URL,
        'photo_observation': PARENT_PHOTO,
        'photo_gallery': {'urls': [PARENT_PHOTO['url']], 'observed_at': PARENT_DETAIL_AT},
        'stock_observation': {'availability': 'available', 'evidence': 'magnit_exact_pdp'},
    }, PARENT_DETAIL_AT)
    snapshots.record_detail(parent_end, YOGURT_SKU, {
        'state': 'verified', 'verified_name': YOGURT_NAME,
        'photo_gallery': {'urls': [PARENT_PHOTO['url']], 'observed_at': PARENT_GALLERY_AT},
    }, PARENT_GALLERY_AT)
    request = {'parent_start': parent_start, 'parent_end': parent_end, 'children': [eggs, milk]}
    return snapshots, request, milk


@pytest.mark.asyncio
async def test_magnit_links_only_verified_variant_fields_and_repeats_idempotently(tmp_path, monkeypatch):
    snapshots, request, child = saved_category_field_evidence(tmp_path, monkeypatch)
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    route = f'/api/catalog-snapshots/{child}'
    sku = {'sku': YOGURT_SKU}
    original_pages = snapshots.pages(child)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            before = (await client.get(route)).raise_for_status().json()
            trace_before = (await client.get(route, params=sku)).raise_for_status().json()
            no_link = (await client.post('/api/catalog-category-audits', json=request)).raise_for_status().json()
            assert no_link['status'] == 'matched' and not no_link.get('field_evidence_link')
            assert not (await client.get(route, params=sku)).raise_for_status().json().get('reused_variant_evidence')

            link_request = {**request, 'link_verified_fields': True}
            linked = (await client.post('/api/catalog-category-audits', json=link_request)).raise_for_status().json()
            manifest = (await client.get(route)).raise_for_status().json()
            trace = (await client.get(route, params=sku)).raise_for_status().json()
            repeated = (await client.post('/api/catalog-category-audits', json=link_request)).raise_for_status().json()
            assert (await client.get(route)).raise_for_status().json() == manifest
            assert (await client.get(route, params=sku)).raise_for_status().json() == trace
    finally:
        await jobs.close()

    assert linked['status'] == repeated['status'] == 'matched'
    link = linked['field_evidence_link']
    assert link['parent_snapshot_id'] == request['parent_end']
    assert link['linked_children'] == repeated['field_evidence_link']['linked_children'] == 2
    reused = manifest['reused_variant_evidence']
    assert reused['parent_snapshot_id'] == request['parent_end']
    assert {field: reused[field] for field in ('exact_name', 'nutrition', 'photo')} == dict.fromkeys(
        ('exact_name', 'nutrition', 'photo'), 1)
    for field in REUSED_FIELDS:
        assert before['field_coverage'][field]['confirmed'] == 0
        assert manifest['field_coverage'][field]['confirmed'] == manifest['field_coverage'][field]['total'] == 1
    assert manifest['field_coverage']['nutrition']['bases'] == {'100g': 1, '100ml': 0}
    for field in ('assortment', 'price', 'availability'):
        assert manifest['field_coverage'][field] == before['field_coverage'][field]
    assert manifest['freshness'] == before['freshness']
    assert manifest['detail_observations'] == before['detail_observations']
    assert trace['detail_observation'] is trace_before['detail_observation'] is None
    assert trace['observed_at'] == trace_before['observed_at'] == stamp(41)
    assert trace['freshness'] == trace_before['freshness']
    assert trace['freshness']['stock']['availability'] == 'unavailable'
    evidence = trace['reused_variant_evidence']
    assert evidence['parent_snapshot_id'] == request['parent_end']
    assert evidence['exact_name'] == {'value': YOGURT_NAME, 'observed_at': PARENT_GALLERY_AT,
                                      'source_url': PARENT_DETAIL_URL}
    assert evidence['nutrition'] == {'value': NUTRITION, 'observed_at': PARENT_DETAIL_AT,
                                      'source_url': PARENT_DETAIL_URL}
    assert evidence['photo'] == PARENT_PHOTO | {'source_url': PARENT_DETAIL_URL}
    assert snapshots.pages(child) == original_pages
    assert snapshots.pages(child)[0]['rows'][0]['offer']['price_rub'] == 49.99


@pytest.mark.asyncio
async def test_magnit_inherits_parent_package_nutrition_conflict_without_resolving_it(tmp_path, monkeypatch):
    snapshots, request, child = saved_category_field_evidence(tmp_path, monkeypatch)
    original_pages = snapshots.pages(child)
    parent = request['parent_end']
    route = f'/api/catalog-snapshots/{child}'
    sku = {'sku': YOGURT_SKU}
    package_nutrition = NUTRITION | {'protein': 6.1}
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            linked = (await client.post('/api/catalog-category-audits', json={**request,
                                                  'link_verified_fields': True})).raise_for_status().json()
            assert linked['status'] == 'matched'
            before = (await client.get(route)).raise_for_status().json()
            trace_before = (await client.get(route, params=sku)).raise_for_status().json()
            assert trace_before['nutrition_evidence']['values'] == NUTRITION
            assert trace_before['nutrition_evidence']['source'] == 'catalog_parent'

            monkeypatch.setattr('grocery.deep_catalog.now', lambda: stamp(80))
            assert snapshots.record_package_label(
                parent, YOGURT_SKU, PARENT_PHOTO['sha256'], name=YOGURT_NAME, package_amount=160,
                package_unit='g', gtin='4600000000008', nutrition=package_nutrition,
            )
            parent_trace = (await client.get(f'/api/catalog-snapshots/{parent}', params=sku)).raise_for_status().json()
            manifest = (await client.get(route)).raise_for_status().json()
            trace = (await client.get(route, params=sku)).raise_for_status().json()
    finally:
        await jobs.close()

    pictured = parent_trace['pictured_package_nutrition']
    assert pictured['nutrition'] == package_nutrition
    assert pictured['branch_comparison'] == {'state': 'conflict', 'different_fields': ['protein']}
    assert parent_trace['detail_observation']['nutrition'] == NUTRITION
    assert parent_trace['nutrition_evidence']['state'] == 'conflicting'
    assert trace['nutrition_evidence']['state'] == 'conflicting'
    assert trace['nutrition_evidence']['source'] == 'catalog_parent'
    assert trace['nutrition_evidence'].get('values') is None
    assert trace['detail_observation'] is None
    evidence = trace['reused_variant_evidence']
    assert evidence['parent_snapshot_id'] == parent
    assert 'nutrition' not in evidence
    assert evidence['nutrition_conflict']['pictured_package_nutrition'] == pictured
    assert evidence['nutrition_conflict']['source_url'] == PARENT_DETAIL_URL
    for field in ('exact_name', 'photo'):
        assert evidence[field] == trace_before['reused_variant_evidence'][field]
    assert manifest['field_coverage']['nutrition']['confirmed'] == 0
    assert manifest['nutrition_evidence']['confirmed'] == 0
    assert manifest['nutrition_evidence']['conflicting'] == 1
    for field in ('assortment', 'price', 'availability', 'exact_name', 'working_photo'):
        assert manifest['field_coverage'][field] == before['field_coverage'][field]
    assert manifest['freshness'] == before['freshness']
    assert trace['freshness'] == trace_before['freshness']
    assert trace['observed_at'] == trace_before['observed_at'] == stamp(41)
    assert snapshots.pages(child) == original_pages


@pytest.mark.asyncio
@pytest.mark.parametrize(('snapshot_role', 'conflict'), [
    ('child', 'variant_unverified'),
    ('child', 'card_not_found'),
    ('child', 'photo_not_found'),
    ('parent', 'card_not_found'),
    ('parent', 'context_unverified'),
])
async def test_magnit_new_exact_reads_gate_inherited_fields(tmp_path, monkeypatch, snapshot_role, conflict):
    snapshots, request, child = saved_category_field_evidence(tmp_path, monkeypatch)
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    route = f'/api/catalog-snapshots/{child}'
    sku = {'sku': YOGURT_SKU}
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            linked = (await client.post('/api/catalog-category-audits', json={**request,
                                                  'link_verified_fields': True})).raise_for_status().json()
            assert linked['status'] == 'matched'
            before = (await client.get(route, params=sku)).raise_for_status().json()
            assert before['reused_variant_evidence']['photo']['sha256'] == PARENT_PHOTO['sha256']

            direct_at = stamp(80)
            detail = {'state': conflict} if conflict != 'photo_not_found' else {
                'state': 'verified', 'verified_name': YOGURT_NAME,
                'photo_gallery': {'urls': [PARENT_PHOTO['url']], 'observed_at': direct_at},
                'photo_observation': {'state': 'not_found', 'checked_at': direct_at},
            }
            snapshot_id = child if snapshot_role == 'child' else request['parent_end']
            snapshots.record_detail(snapshot_id, YOGURT_SKU, detail, direct_at)
            manifest = (await client.get(route)).raise_for_status().json()
            trace = (await client.get(route, params=sku)).raise_for_status().json()
    finally:
        await jobs.close()

    if snapshot_role == 'child':
        assert trace['detail_observation']['last_attempt_state'] == detail['state']
    else:
        assert trace['detail_observation'] is None
    assert trace['freshness'] == before['freshness']
    assert manifest['field_coverage']['working_photo']['confirmed'] == 0
    if conflict != 'photo_not_found':
        assert not trace.get('reused_variant_evidence')
        assert all(manifest['field_coverage'][field]['confirmed'] == 0 for field in REUSED_FIELDS)
    else:
        assert trace['detail_observation']['photo_observation']['state'] == 'not_found'
        evidence = trace['reused_variant_evidence']
        assert 'photo' not in evidence and 'exact_name' not in evidence
        assert evidence['nutrition']['observed_at'] == PARENT_DETAIL_AT
        assert manifest['field_coverage']['nutrition']['confirmed'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'status_code', 'reason'), [
    ('other_branch', 422, 'snapshot_context_mismatch'),
    ('outside_window', 200, 'snapshots_outside_observation_window'),
    ('variant_differs', 200, 'category_membership_mismatch'),
    ('missing_variant_replay', 422, 'category_field_variant_windows_unverified'),
    ('gtin_differs', 200, None),
])
async def test_magnit_projects_fields_only_for_reconciled_exact_packages(tmp_path, monkeypatch, case, status_code, reason):
    _, request, child = saved_category_field_evidence(tmp_path, monkeypatch, case)
    app = FastAPI()
    jobs = install(app, SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path)))
    route = f'/api/catalog-snapshots/{child}'
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            response = await client.post('/api/catalog-category-audits', json={**request,
                                                   'link_verified_fields': True})
            manifest = (await client.get(route)).raise_for_status().json()
            trace = (await client.get(route, params={'sku': YOGURT_SKU})).raise_for_status().json()
    finally:
        await jobs.close()

    assert response.status_code == status_code
    body = response.json()
    if reason is not None:
        assert body.get('reason') == reason or body.get('detail') == reason
    if case == 'missing_variant_replay':
        assert manifest['category_listing']['declared_count_matched'] is True
        assert manifest['category_listing']['head_variants_rechecked'] is False
    if case == 'gtin_differs':
        assert body['status'] == 'matched' and body['field_evidence_link']['linked_children'] == 2
    else:
        assert not (body.get('field_evidence_link') or {}).get('linked_children')
    assert not trace.get('reused_variant_evidence')
    assert all(manifest['field_coverage'][field]['confirmed'] == 0 for field in REUSED_FIELDS)


def test_linked_photo_with_shared_bytes_and_changed_listing_is_excluded(tmp_path, monkeypatch):
    snapshots, request, child = saved_category_field_evidence(tmp_path, monkeypatch)
    link_category_fields(snapshots, CatalogCategoryAuditRequest(**request, link_verified_fields=True))
    before = snapshots.trace(child, YOGURT_SKU)['reused_variant_evidence']
    assert before['photo']['sha256'] == PARENT_PHOTO['sha256']

    second_url = 'https://images-foodtech.magnit.ru/fixture/1001.png'
    snapshots.record_detail(request['parent_end'], '1001', {
        'state': 'verified', 'verified_name': 'Яйца С1 10 шт',
        'photo_gallery': {'urls': [second_url], 'observed_at': stamp(69)},
        'photo_observation': PARENT_PHOTO | {'url': second_url, 'checked_at': stamp(70)},
        'source_url': PARENT_DETAIL_URL.replace(YOGURT_SKU, '1001'),
    }, stamp(69))
    after = snapshots.trace(child, YOGURT_SKU)['reused_variant_evidence']
    assert 'photo' not in after and after['nutrition'] == before['nutrition']
    assert snapshots.manifest(child)['field_coverage']['working_photo']['confirmed'] == 0

    # A new contradictory listing window must not inherit the previous relationship.
    assert snapshots.record(child, store=STORE, channel='magnit_in_store', offset=40, total=41,
                            next_offset=None, rows=[{'sku': '1007', 'name': 'Молоко 900 мл',
                                                     'price_state': 'price_missing', 'offer': None}],
                            observed_at=stamp(76), category_echo=MILK)
    assert 'reused_variant_evidence' not in snapshots.trace(child, YOGURT_SKU)
