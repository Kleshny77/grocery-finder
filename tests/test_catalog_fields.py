import pytest

from grocery.catalog_fields import catalog_field_coverage
from grocery.catalog_progress import CatalogProgress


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
