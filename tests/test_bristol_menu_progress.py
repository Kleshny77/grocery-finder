from datetime import datetime, timezone

import pytest

from grocery.catalog_progress import CatalogProgress


NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc).timestamp()
STORE = {'id': 'test-bristol', 'name': 'Бристоль', 'address': 'Москва, Тестовая улица, 9'}
CATEGORIES = [
    {'id': 135, 'title': 'Молочные продукты', 'slug': 'molochnye-135'},
    {'id': 137, 'title': 'Кондитерские изделия', 'slug': 'konditerskie-137'},
    {'id': 138, 'title': 'Бакалея', 'slug': 'bakaleya-138'},
    {'id': 139, 'title': 'Рыба', 'slug': 'ryba-139'},
]


def menu(fingerprint='menu-a', *, seen=NOW - 90):
    return {'fingerprint': fingerprint, 'observed_at': datetime.fromtimestamp(seen, timezone.utc).isoformat(),
            'retailer_menu_rows': 12, 'categories': CATEGORIES}


def record_category(progress, category, ids, *, seen=NOW - 60, observed_menu=None, query=None, store=STORE,
                    offset=0, next_offset=None, reached_end=False, head_verified=False, total=None, priced=()):
    descriptor = {'category_id':category['id'], 'title':category['title'], 'slug':category['slug'],
                  'head_verified':head_verified, 'bristol_food_menu':observed_menu or menu()}
    if 'parent_id' in category:
        descriptor.update(parent_id=category['parent_id'], parent_title=category['parent_title'])
    progress.record(
        'bristol', store, 'direct', query or f'категория {category["id"]}', ids,
        scope='published_product_category', offset=offset, next_offset=next_offset,
        total=total, complete=reached_end, observed_at=seen,
        sku_prices={sku: {'price_rub': 75} for sku in priced},
        published_category=descriptor,
    )


def test_bristol_menu_uses_latest_started_pass_and_unions_distinct_read_skus(tmp_path):
    progress = CatalogProgress(tmp_path)
    dairy, sweets, groceries, fish = CATEGORIES
    record_category(progress, dairy, ['9001'], seen=NOW - 80, next_offset=1, priced=['9001'])
    record_category(progress, dairy, ['10', '11'], seen=NOW - 55, query='категория Молочные продукты',
                    next_offset=2, priced=['10', '11'])
    record_category(progress, dairy, ['9002'], seen=NOW - 40, offset=1, reached_end=True, head_verified=True)
    record_category(progress, sweets, ['11', '12'], reached_end=True, head_verified=True, priced=['11'])
    record_category(progress, groceries, ['12', '13'], reached_end=True, head_verified=True, total=2, priced=['13'])

    result = progress.bristol_menu_progress(STORE['id'], now=NOW)
    assert result['store'] == STORE and result['retailer_menu_rows'] == 12
    assert result['observed_food_category_count'] == 4 and result['started_category_count'] == 3
    assert result['end_reached_category_count'] == 2 and result['known_complete_category_count'] == 1
    assert result['missing_category_count'] == 1 and result['full_assortment_verified'] is False
    summaries = {item['id']: item for item in result['categories']}
    assert summaries[dairy['id']] == {**dairy, 'status': 'in_progress', 'unique_products_read': 2,
                                      'with_saved_price_evidence': 2, 'declared_sku_total': None}
    assert summaries[sweets['id']]['status'] == 'end_reached'
    assert summaries[sweets['id']]['declared_sku_total'] is None
    assert summaries[groceries['id']]['status'] == 'known_complete'
    assert summaries[groceries['id']]['declared_sku_total'] == 2
    assert summaries[fish['id']]['status'] == 'missing'
    assert result['listing_evidence'] == {'rows_across_categories': 6, 'unique_skus': 4,
                                          'skus_in_multiple_categories': 2, 'overlapping_memberships': 2,
                                          'skus_with_saved_price_evidence': 3}
    assert all('categories' not in row['published_category']['bristol_food_menu'] for row in progress.rows())
    assert progress.bristol_menu_progress('different-branch', now=NOW) is None


def test_bristol_menu_excludes_other_fingerprints_and_addresses(tmp_path):
    progress = CatalogProgress(tmp_path)
    dairy, sweets, groceries, fish = CATEGORIES
    active_menu = menu('menu-b', seen=NOW - 20)
    record_category(progress, dairy, ['99'], seen=NOW - 70, next_offset=1, priced=['99'])
    record_category(progress, sweets, ['98'], reached_end=True, head_verified=True, priced=['98'])
    record_category(progress, dairy, ['10'], observed_menu=active_menu, seen=NOW - 15, offset=1,
                    reached_end=True, head_verified=True, priced=['10'])
    record_category(progress, groceries, ['11'], observed_menu=menu('menu-b', seen=NOW - 25), seen=NOW - 18,
                    store={**STORE, 'address': 'Москва, Другая улица, 8'}, reached_end=True, head_verified=True)
    record_category(progress, fish, ['12'], observed_menu=active_menu, seen=NOW - 10,
                    reached_end=True, total=1, head_verified=False)

    reopened = CatalogProgress(tmp_path)
    result = reopened.bristol_menu_progress(STORE['id'], now=NOW)
    assert result['fingerprint'] == 'menu-b' and result['store'] == STORE
    assert result['started_category_count'] == result['missing_category_count'] == 2
    assert result['end_reached_category_count'] == result['known_complete_category_count'] == 0
    assert [item['status'] for item in result['categories']] == ['in_progress', 'missing', 'missing', 'in_progress']
    assert result['listing_evidence']['unique_skus'] == 2
    assert result['listing_evidence']['skus_with_saved_price_evidence'] == 1
    dairy_pass, = [row for row in reopened.rows() if row['published_category']['category_id'] == dairy['id']]
    assert dairy_pass['unique_products_read'] == 1 and dairy_pass['starts_at_zero'] is False


@pytest.mark.parametrize('bad_observation', ['previous_day', 'future', 'conflicting_menu', 'conflicting_address'])
def test_bristol_menu_refuses_stale_future_or_ambiguous_menu(tmp_path, bad_observation):
    progress = CatalogProgress(tmp_path)
    dairy, sweets, *_ = CATEGORIES
    if bad_observation in {'previous_day', 'future'}:
        # Twenty hours is inside the age limit but crosses midnight in Moscow.
        seen = NOW - 20 * 3600 if bad_observation == 'previous_day' else NOW + 60
        record_category(progress, dairy, ['10'], seen=seen, observed_menu=menu(seen=seen), reached_end=True)
    else:
        record_category(progress, dairy, ['10'], reached_end=True)
        record_category(progress, sweets, ['11'], reached_end=True,
                        observed_menu=menu('menu-b' if bad_observation == 'conflicting_menu' else 'menu-a'),
                        store={**STORE, 'address': 'Москва, Другая улица, 8'} if bad_observation == 'conflicting_address' else STORE)
    assert progress.bristol_menu_progress(STORE['id'], now=NOW) is None


def test_bristol_menu_does_not_restore_an_older_alias_after_reset(tmp_path):
    progress = CatalogProgress(tmp_path)
    dairy = CATEGORIES[0]
    record_category(progress, dairy, ['101'], seen=NOW - 80, reached_end=True, head_verified=True)
    alias = 'категория Молочные продукты'
    record_category(progress, dairy, ['201'], seen=NOW - 40, query=alias, next_offset=1)
    progress.record(
        'bristol', STORE, 'direct', alias, [], scope='published_product_category',
        next_offset=0, pages_read=0, observed_at=NOW - 10,
        published_category={'category_id':dairy['id'], 'title':dairy['title'], 'slug':dairy['slug'],
                            'head_verified':False},
    )
    result = progress.bristol_menu_progress(STORE['id'], now=NOW)
    assert result['observed_food_category_count'] == 4
    assert result['end_reached_category_count'] == 0
    assert result['categories'][0]['status'] == 'in_progress'
    assert result['listing_evidence']['unique_skus'] == 0


def test_bristol_menu_joins_child_passes_only_under_the_published_parent(tmp_path):
    progress = CatalogProgress(tmp_path)
    ordinary_sweets = CATEGORIES[1]
    baby_food = {'id':367, 'title':'Детское питание', 'slug':'dlq-detej',
                 'parent_id':364, 'parent_title':'Для детей'}
    child_sweets = {**baby_food, 'id':477, 'title':ordinary_sweets['title']}
    observed_menu = {**menu(), 'categories':[ordinary_sweets,baby_food,child_sweets]}
    record_category(progress, ordinary_sweets, ['101','102'], observed_menu=observed_menu,
                    reached_end=True, head_verified=True, priced=['101','102'])
    record_category(progress, baby_food, ['201','202'], observed_menu=observed_menu,
                    reached_end=True, head_verified=True, priced=['201'])
    record_category(progress, child_sweets, ['102'], observed_menu=observed_menu,
                    reached_end=True, head_verified=True, priced=['102'])
    record_category(progress, {**baby_food,'parent_id':999}, ['301'], query='wrong parent',
                    seen=NOW-15, observed_menu=observed_menu, reached_end=True, head_verified=True, priced=['301'])

    result = progress.bristol_menu_progress(STORE['id'], now=NOW)
    assert result['observed_food_category_count'] == 3 and result['end_reached_category_count'] == 3
    assert result['known_complete_category_count'] == 0 and result['full_assortment_verified'] is False
    assert result['listing_evidence'] == {'rows_across_categories': 5, 'unique_skus': 4,
                                          'skus_in_multiple_categories': 1, 'overlapping_memberships': 1,
                                          'skus_with_saved_price_evidence': 3}
    assert [category.get('parent_id') for category in result['categories']] == [None,364,364]
