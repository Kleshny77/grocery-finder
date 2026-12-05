from datetime import datetime, timedelta, timezone

import pytest

from grocery.catalog_fields import catalog_field_coverage
from grocery.catalog_progress import CatalogProgress
from grocery.deep_catalog import branch_card_freshness, kbju_complete, snapshot_nutrition_evidence


def test_catalog_field_coverage_intersects_evidence_and_keeps_nutrition_bases_distinct():
    result = catalog_field_coverage(
        ['1001', '1002', '1003', '1004', '1001'], reported_total=6,
        price={'1001', '1002', '1003', 'outside'},
        availability={'1001', '1002', '1004', 'outside'},
        nutrition={'1001': '100g', '1002': '100ml', '1003': '100g', '1004': 'serving', 'outside': '100ml'},
        exact_name={'1001', '1002', '1004', 'outside'},
        working_photo={'1001', '1003', '1004', 'outside'},
    )
    assert result == {
        'assortment': {'confirmed': 4, 'total': 6, 'total_basis': 'source_reported'},
        'price': {'confirmed': 3, 'total': 4},
        'availability': {'confirmed': 3, 'total': 4},
        'nutrition': {'confirmed': 3, 'total': 4, 'bases': {'100g': 2, '100ml': 1}},
        'exact_name': {'confirmed': 3, 'total': 4},
        'working_photo': {'confirmed': 3, 'total': 4},
        'complete_card': {'confirmed': 1, 'total': 4},
    }


@pytest.mark.parametrize('reported_total', [None, -1, 0, 1, True, 2.0, '2'])
def test_catalog_field_coverage_keeps_observed_denominators_when_assortment_total_is_unknown(reported_total):
    result = catalog_field_coverage(['001', '002'], reported_total=reported_total,
                                    price={'1'}, nutrition={'001': 'unknown'}, exact_name=None)
    assert result['assortment'] == {'confirmed': 2, 'total': None, 'total_basis': 'unknown'}
    for field in ('price', 'availability', 'exact_name', 'working_photo', 'complete_card'):
        assert result[field] == {'confirmed': 0, 'total': 2}
    assert result['nutrition'] == {'confirmed': 0, 'total': 2, 'bases': {'100g': 0, '100ml': 0}}


def test_catalog_field_coverage_accepts_explicit_zero_but_not_false_for_no_observed_skus():
    empty = catalog_field_coverage([], reported_total=0, working_photo={'outside'})
    assert empty['assortment'] == {'confirmed': 0, 'total': 0, 'total_basis': 'source_reported'}
    assert empty['working_photo'] == empty['complete_card'] == {'confirmed': 0, 'total': 0}
    invalid = catalog_field_coverage([], reported_total=False)
    assert invalid['assortment'] == {'confirmed': 0, 'total': None, 'total_basis': 'unknown'}


@pytest.mark.parametrize('extra, complete', [
    ({}, True),
    ({'basis': '100ml', 'ranges': {}}, True),
    ({'ranges': {'fat': [0, 0]}}, True),
    ({'ranges': {'fiber': [1, 2]}}, True),
    ({'ranges': {'fat': [0, 2]}}, False),
    ({'ranges': {'kcal': [72, 72]}}, False),
    ({'ranges': {'fat': [False, False]}}, False),
])
def test_complete_kbju_requires_an_exact_value_for_each_required_nutrient(extra, complete):
    label = {'basis': '100g', 'kcal': 75, 'protein': 12, 'fat': 0, 'carbs': 7} | extra
    assert kbju_complete(label) is complete
    row = {'name': 'Творог 200 г', 'offer': {'nutrition': label}}
    evidence = snapshot_nutrition_evidence(row, {'observed_at': '2026-12-04T18:00:00+00:00'}, {}, {}, {})
    assert evidence['state'] == ('catalog_only' if complete else 'unknown')


def test_branch_card_freshness_independently_ages_catalog_prices_and_availability():
    clock = datetime(2026, 12, 4, 18, tzinfo=timezone.utc)
    current = (clock - timedelta(minutes=3)).isoformat()
    recent_price = (clock - timedelta(hours=2)).isoformat()
    old_price = (clock - timedelta(days=2)).isoformat()
    future = (clock + timedelta(minutes=1)).isoformat()
    prices = {
        '1': {'price_rub': 70, 'observed_at': recent_price},
        '2': {'price_rub': 65, 'observed_at': old_price},
        '3': {'price_rub': 60, 'observed_at': current, 'price_valid_until': recent_price},
        '4': {'price_rub': 55, 'observed_at': future},
        '5': {'price_rub': 50, 'observed_at': current, 'price_valid_until': 'unverified'},
    }
    cards = {
        '1': {'published_availability': 'out_of_stock', 'observed_at': recent_price},
        '2': {'published_availability': 'out_of_stock', 'observed_at': current},
        '3': {'published_availability': 'limited', 'observed_at': current},
        '4': {'published_availability': 'in_stock', 'observed_at': future},
        '5': {'published_availability': 'unknown', 'observed_at': current},
    }
    result = branch_card_freshness(prices, prices, cards, clock)
    assert result['price'] == {'fresh': 1, 'stale': 1, 'expired': 1, 'unknown': 2}
    assert result['stock'] == {'fresh': 2, 'stale': 1, 'expired': 0, 'unknown': 2}
    assert result['catalog_availability'] == {'available': 0, 'unavailable': 1, 'limited': 1, 'unknown': 3}


def test_catalog_progress_does_not_round_an_unfinished_read_to_100_percent(tmp_path):
    progress = CatalogProgress(tmp_path)
    store = {'id': '185', 'name': 'Магнолия', 'address': 'Тестовая улица, 9'}
    scope = 'published_product_category'
    progress.record('magnolia', store, 'direct', 'категория Молоко', list(map(str, range(1, 2000))),
                    next_offset=1999, total=2000, scope=scope)
    row, = progress.rows()
    assert row['unique_products_read'] == 1999 and row['remaining_rows'] == 1
    assert row['percent'] == 99.9 and not row['complete']

    progress.record('magnolia', store, 'direct', 'категория Молоко', ['2000'],
                    offset=1999, total=2000, complete=True, scope=scope)
    row, = progress.rows()
    assert row['complete'] and row['percent'] == 100
    assert not row['full_assortment_verified']
