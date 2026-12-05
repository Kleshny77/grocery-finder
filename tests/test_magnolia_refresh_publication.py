"""A new addressed Magnolia generation cannot replace the accepted prefix."""
from copy import deepcopy
from datetime import datetime, timezone
import sqlite3
from uuid import uuid4

import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.magnolia import BASE


PATH = '/catalog/moloko_syr_yaytsa/moloko/'
CATEGORY = {'path': PATH, 'title': 'Молоко', 'path_titles': [
    {'path': '/catalog/moloko_syr_yaytsa/', 'title': 'Молоко, сыр, яйца'},
    {'path': PATH, 'title': 'Молоко'}], 'native_category_id': 394}
STORE = {'id': '9', 'name': 'Магнолия', 'address': 'Тестовая улица, 9',
         'latitude': 55.8, 'longitude': 37.75}
START = datetime(2026, 12, 5, 9, tzinfo=timezone.utc).timestamp()


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def page(progress, stamp, ids, *, marker=None, **changes):
    anchors = {sku: {'sku': sku, 'name': f'Молоко {sku} 900 г', 'path': f'/catalog/moloko_{sku}/',
                     'measure': 'шт', 'photo_urls': []} for sku in ids if sku is not None}
    args = dict(source='magnolia', store=deepcopy(STORE), channel='direct', query=PATH,
                ids=ids, scope='published_product_category', pass_context=PATH,
                published_category=deepcopy(CATEGORY), offset=[0, 0], next_offset=None, total=len(ids),
                complete=True, observed_at=stamp, variant_anchors=anchors,
                sku_prices={sku: {'price_rub': 90, 'observed_at': iso(stamp)} for sku in anchors})
    args.update(changes)
    if marker is not None:
        args['magnolia_refresh'] = marker
    return progress.record(**args)


def accepted(progress):
    return progress.saved_pass('magnolia', STORE['id'], 'direct', PATH, PATH)


def saved_fields(progress):
    with sqlite3.connect(progress.path) as db:
        return db.execute('SELECT * FROM magnolia_field_observations ORDER BY pass_key,generation,sku').fetchall()


def seed(runtime):
    progress = CatalogProgress(runtime)
    original = page(progress, START, ['101', '102'])
    anchor = original['variant_anchors']['101']
    fields = {'detail_status': 'verified', 'observed_at': iso(START + 1), 'source_url': BASE + anchor['path'],
              'variant_anchor': anchor, 'exact_name': anchor['name'], 'published_availability': 'unknown',
              'nutrition': {'basis': '100g', 'kcal': 42, 'protein': 3, 'fat': 0, 'carbs': 5},
              'photo': {'state': 'not_published'}}
    assert progress.record_magnolia_fields(original, '101', anchor, fields)
    return progress, original, {'from_started_at': START, 'generation': uuid4().hex}


def public(progress, monkeypatch):
    monkeypatch.setattr('grocery.catalog_progress.time.time', lambda: START + 600)
    row, = progress.rows()
    return row


def test_refresh_survives_reopen_and_publishes_only_complete_generation(tmp_path, monkeypatch):
    progress, original, marker = seed(tmp_path)
    fields = saved_fields(progress)
    first = page(progress, START + 10, ['201', '202'], marker=marker,
                 next_offset=[1, 0], total=3, complete=False, batch_id='opening')
    assert first['ids'] == ['201', '202'] and first['complete'] is False
    assert accepted(progress) == original and saved_fields(progress) == fields
    assert progress.saved_magnolia_category('9', PATH, PATH)['sku_fields']['101']['nutrition']['fat'] == 0
    assert progress.saved_magnolia_refresh('9', PATH, PATH, marker['generation']) == first
    view = public(progress, monkeypatch)
    assert view['started_at'] == START and view['unique_products_read'] == 2
    assert view['field_coverage']['nutrition']['confirmed'] == 1
    assert view['refresh_pending'] == {'generation': marker['generation'], 'from_started_at': START,
                                       'observed_at': START + 10, 'observed_skus': 2, 'next_offset': [1, 0]}

    reopened = CatalogProgress(tmp_path)
    current = page(reopened, START + 20, ['203'], marker=marker, offset=[1, 0], total=3, batch_id='tail')
    assert current == accepted(reopened) and current['complete'] is True
    assert current['ids'] == ['201', '202', '203'] and current['started_at'] == START + 10
    assert reopened.saved_magnolia_refresh('9', PATH, PATH) is None
    assert reopened.archived_magnolia_pass('9', PATH, PATH, START) == original
    assert saved_fields(reopened) == fields
    with sqlite3.connect(reopened.path) as db:
        assert db.execute('SELECT state,snapshot FROM magnolia_category_refreshes').fetchall() == [('published', None)]
    view = public(reopened, monkeypatch)
    assert 'refresh_pending' not in view and view['field_coverage']['nutrition']['confirmed'] == 0
    assert view['full_assortment_verified'] is False
    # Both receipt replay and a delayed old-generation window leave the new snapshot untouched.
    page(reopened, START + 10, ['201', '202'], marker=marker,
         next_offset=[1, 0], total=3, complete=False, batch_id='opening')
    page(reopened, START + 100, ['999'], marker=marker)
    assert accepted(reopened) == current
    assert reopened.archived_magnolia_pass('9', PATH, PATH, START) == original


@pytest.mark.parametrize('fault', ['duplicate', 'gap', 'total_changed', 'missing_total', 'failure', 'page_gap'])
def test_bad_or_unknown_terminal_retains_original_accepted_snapshot(tmp_path, fault):
    progress, original, marker = seed(tmp_path)
    first = page(progress, START + 10, ['201', '202'], marker=marker,
                 next_offset=[1, 0], total=3, complete=False)
    changes = {'offset': [1, 0], 'total': 3}
    ids = ['203']
    if fault == 'duplicate':
        ids = ['201']
    elif fault == 'gap':
        changes['offset'] = [2, 0]
    elif fault == 'total_changed':
        changes['total'] = 4
    elif fault == 'missing_total':
        changes['total'] = None
    elif fault == 'failure':
        changes['error'] = 'rate_limited'
    elif fault == 'page_gap':
        changes['page_gaps'] = [{'offset': 1, 'missing': 1}]
    page(progress, START + 20, ids, marker=marker, **changes)
    assert accepted(progress) == original
    pending = progress.saved_magnolia_refresh('9', PATH, PATH)
    assert pending['complete'] is False
    assert progress.archived_magnolia_pass('9', PATH, PATH, START) is None
    if fault == 'gap':
        assert pending == first


def test_explicit_zero_page_reset_retains_accepted_and_clears_only_staged_prefix(tmp_path):
    progress, original, marker = seed(tmp_path)
    page(progress, START + 10, ['201'], marker=marker, next_offset=[1, 0], total=2, complete=False)
    reset = page(progress, START + 20, [], marker=marker, next_offset=[0, 0], total=None,
                 complete=False, pages_read=0, published_category={key: value for key, value in CATEGORY.items()
                                                                 if key != 'native_category_id'})
    assert reset['ids'] == [] and reset['pages'] == 0 and not reset['complete']
    assert accepted(progress) == original
    # A page observed before the reset cannot fill the reset's new prefix.
    page(progress, START + 15, ['202'], marker=marker, offset=[1, 0], total=2)
    assert progress.saved_magnolia_refresh('9', PATH, PATH) == reset
    fresh = page(progress, START + 30, ['301'], marker=marker)
    assert fresh['complete'] and accepted(progress)['ids'] == ['301']


def test_superseded_generation_cannot_restart_even_with_a_later_timestamp(tmp_path):
    progress, original, marker = seed(tmp_path)
    page(progress, START + 10, ['201'], marker=marker, next_offset=[1, 0], total=2, complete=False)
    newer = {'from_started_at': START, 'generation': uuid4().hex}
    current = page(progress, START + 20, ['301'], marker=newer,
                   next_offset=[1, 0], total=2, complete=False)
    page(progress, START + 30, ['999'], marker=marker)
    assert accepted(progress) == original
    assert progress.saved_magnolia_refresh('9', PATH, PATH) == current
    assert progress.saved_magnolia_refresh('9', PATH, PATH, marker['generation']) is None
    with sqlite3.connect(progress.path) as db:
        assert db.execute('SELECT state,snapshot FROM magnolia_category_refreshes WHERE generation=?',
                          (marker['generation'],)).fetchone() == ('superseded', None)


@pytest.mark.parametrize('fault', ['address', 'coordinates', 'title', 'lineage', 'native_id', 'old_generation'])
def test_refresh_requires_same_exact_branch_category_and_original_generation(tmp_path, fault):
    progress, original, marker = seed(tmp_path)
    store, category = deepcopy(STORE), deepcopy(CATEGORY)
    if fault == 'address':
        store['address'] = 'Другая улица, 9'
    elif fault == 'coordinates':
        store['latitude'] += .1
    elif fault == 'title':
        category['title'] = 'Сливки'
    elif fault == 'lineage':
        category['path_titles'][0]['title'] = 'Другой родитель'
    elif fault == 'native_id':
        category['native_category_id'] = 999
    else:
        marker['from_started_at'] -= 1
    page(progress, START + 10, ['201'], marker=marker, store=store, published_category=category)
    assert accepted(progress) == original and progress.saved_magnolia_refresh('9', PATH, PATH) is None


def test_empty_confirmed_category_can_publish_zero_and_unknown_size_cannot(tmp_path):
    progress, original, marker = seed(tmp_path)
    unknown = page(progress, START + 10, [], marker=marker, total=None)
    assert unknown['end_reached'] is True and unknown['complete'] is False
    assert accepted(progress) == original
    # A new generation is required to restart a completed-but-unmeasured attempt.
    marker = {'from_started_at': START, 'generation': uuid4().hex}
    empty = page(progress, START + 20, [], marker=marker, total=0)
    assert accepted(progress) == empty and empty['complete'] is True and empty['total'] == 0
    assert empty['ids'] == [] and progress.archived_magnolia_pass('9', PATH, PATH, START) == original


def test_stage_cannot_cross_moscow_day_without_an_explicit_reset(tmp_path):
    progress, original, marker = seed(tmp_path)
    first = page(progress, START + 10, ['201'], marker=marker, next_offset=[1, 0], total=2, complete=False)
    page(progress, START + 86400, ['202'], marker=marker, offset=[1, 0], total=2)
    assert accepted(progress) == original and progress.saved_magnolia_refresh('9', PATH, PATH) == first


@pytest.mark.parametrize('marker', [None, {}, {'from_started_at': START, 'generation': 'wrong'},
    {'from_started_at': True, 'generation': uuid4().hex}])
def test_invalid_refresh_marker_is_rejected_without_altering_pass(tmp_path, marker):
    progress, original, _ = seed(tmp_path)
    if marker is None:
        marker = {'from_started_at': START, 'generation': uuid4().hex}
        changes = {'total': True}
    else:
        changes = {}
    with pytest.raises(ValueError, match='magnolia_refresh_unverified'):
        page(progress, START + 10, [], marker=marker, **changes)
    assert accepted(progress) == original
