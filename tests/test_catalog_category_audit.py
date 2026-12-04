from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from grocery.catalog_progress import CatalogProgress
from grocery.deep_catalog import CATEGORY_SCOPE, CatalogSnapshots
from grocery.promotion_scan import install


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
    ('missing_one_child', 'inconclusive', 'missing_child_snapshots'),
    ('missing_all_children', 'inconclusive', 'missing_child_snapshots'),
    ('parent_changed', 'inconclusive', 'parent_changed'),
    ('children_differ', 'different', 'category_membership_mismatch'),
    ('variant_differs', 'different', 'category_membership_mismatch'),
    ('early_child', 'inconclusive', 'snapshots_outside_observation_window'),
    ('short_child', 'inconclusive', 'snapshot_listing_incomplete'),
    ('foreign_store', None, None),
])
async def test_magnit_category_audit_compares_bracketed_child_union(tmp_path, monkeypatch, case,
                                                                 expected_status, expected_reason):
    path = CatalogProgress(tmp_path).path
    snapshots = CatalogSnapshots(path)

    def save(node, skus, started, store=STORE):
        monkeypatch.setattr('grocery.deep_catalog.now', lambda: stamp(started))
        category = {**node, 'path': [PARENT] if node == PARENT else [PARENT, node],
                    'child_ids': [EGGS['id'], MILK['id']] if node == PARENT else []}
        ident = snapshots.start('magnit', store, 'magnit_in_store', {}, 40, scope=CATEGORY_SCOPE, category=category)
        rows = [{'sku': sku, 'name': f'Товар {sku}', 'offer': None, 'price_state': 'price_missing'} for sku in skus]
        if case == 'variant_differs' and node == MILK:
            rows[-1]['name'] += ' 200 г'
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

    if case == 'foreign_store':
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
