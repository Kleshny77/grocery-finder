from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from grocery.catalog_generations import CatalogGenerations
from grocery.deep_catalog import CATEGORY_SCOPE, CatalogSnapshots, listing_variant_fingerprint, ordered_listing_variants
from grocery.magnit_tree_evidence import CHANNEL, batch_checkpoints, record_menu, tree_progress


STORE = {'id': '541', 'name': 'Магнит', 'address': 'Москва, Тестовая улица, 9',
         'latitude': 55.8, 'longitude': 37.75}
PRICE = {'order': 'asc', 'type': 'price'}
POPULAR = {'order': 'desc', 'type': 'popularity'}


def menu():
    root = {'id': 100, 'title': 'Молочный прилавок'}
    children = [{'id': 101, 'title': 'Молоко'}, {'id': 102, 'title': 'Творог'}, {'id': 103, 'title': 'Сыры'}]
    return [{**root, 'path': [root], 'child_ids': [node['id'] for node in children]},
            *[{**node, 'path': [root, node], 'child_ids': []} for node in children]]


@pytest.fixture
def history(tmp_path, monkeypatch):
    base = datetime.now(timezone.utc) - timedelta(hours=1)

    def at(seconds):
        return (base + timedelta(seconds=seconds)).isoformat()

    def start_at(seconds):
        monkeypatch.setattr('grocery.deep_catalog.now', lambda: at(seconds))

    return CatalogSnapshots(tmp_path/'catalog-progress.sqlite3'), at, start_at


def listing(sku, name, store=STORE, *, priced=True):
    state = 'priced' if priced else 'price_missing'
    offer = {'id': sku, 'store': store, 'source': 'magnit', 'sales_channel': CHANNEL,
             'store_context_verified': True, 'price_rub': 115.0}
    return {'sku': sku, 'name': name, 'price_state': state,
            'offer': offer if priced else None, 'availability': 'available' if priced else 'unknown'}


def save_listing(ledger, category, rows, observed_at, *, store=STORE, digest=None, menu_time=None,
                 menu_first=None, total=None, next_offset=None, verify_variants=True, sort=PRICE):
    total = len(rows) if total is None else total
    category_echo = {key: category[key] for key in ('id', 'title')}
    epoch = {'menu_first_observed_at': menu_first} if menu_first is not None else {}
    ident = ledger.start('magnit', store, CHANNEL, sort, max(len(rows), 1),
                         scope=CATEGORY_SCOPE, category=category, menu_sha256=digest, menu_observed_at=menu_time,
                         **epoch)
    replay = None
    if next_offset is None:
        replay = {'category_id': category['id'], 'total': total, 'observed_at': observed_at,
                  'ordered_sku_ids': [row['sku'] for row in rows]}
        if verify_variants:
            replay['ordered_variants_sha256'] = listing_variant_fingerprint(ordered_listing_variants(rows))
    ledger.record(ident, store=store, channel=CHANNEL, offset=0, total=total, next_offset=next_offset,
                  observed_at=observed_at, rows=rows, category_echo=category_echo, category_head_replay=replay)
    return ident


def categories(report):
    return {entry['id']: entry for entry in report['categories']}


def test_menu_is_canonical_and_newer_validated_observations_win(history):
    ledger, at, _ = history
    nodes = menu()
    digest, first_observed_at = record_menu(ledger, STORE, '1', nodes, at(1))
    shuffled = deepcopy(nodes)
    shuffled[0]['child_ids'].reverse()
    assert record_menu(ledger, STORE, '1', list(reversed(shuffled)), at(5)) == (digest, first_observed_at)

    assert record_menu(ledger, STORE, '6', nodes, at(0))[0] != digest
    report = tree_progress(ledger, STORE['id'])
    assert report['menu_observed_at'] == at(5)
    assert report['menu_first_observed_at'] == at(1)
    assert report['menu_sha256'] == digest
    assert report['store_type'] == '1'
    assert report['category_counts'] == {'total': 4, 'read': 0, 'not_read': 4,
                                         'declared_count_matched': 0, 'partial': 0}
    assert tree_progress(ledger, '9876') is None


@pytest.mark.parametrize('bad_tree', ['empty', 'duplicate', 'missing_child', 'bad_parent', 'invalid_path'])
def test_malformed_tree_cannot_replace_valid_branch_menu(history, bad_tree):
    ledger, at, _ = history
    nodes = menu()
    digest, _ = record_menu(ledger, STORE, '1', nodes, at(1))
    wrong = deepcopy(nodes)
    if bad_tree == 'empty':
        wrong.clear()
    elif bad_tree == 'duplicate':
        wrong.append(wrong[1])
    elif bad_tree == 'missing_child':
        wrong.pop()
    elif bad_tree == 'bad_parent':
        wrong[0]['child_ids'].pop()
    elif bad_tree == 'invalid_path':
        wrong[1]['path'][0]['title'] = 'Другой корень'
    with pytest.raises(ValueError):
        record_menu(ledger, STORE, '1', wrong, at(2))
    report = tree_progress(ledger, STORE['id'])
    assert report['menu_sha256'] == digest
    assert report['menu_observed_at'] == at(1)


def test_rejected_windows_do_not_replace_supported_branch_coverage(history):
    ledger, at, start_at = history
    nodes = menu()
    digest, first_observed_at = record_menu(ledger, STORE, '1', nodes, at(1))
    current = {'digest': digest, 'menu_time': at(1), 'menu_first': at(1)}

    start_at(5)
    previous = save_listing(ledger, nodes[1], [listing('1', 'Молоко 900 мл')], at(6), **current)
    start_at(10)
    rejected = save_listing(ledger, nodes[1], [listing('2', 'Молоко 500 мл')], at(11),
                            total=2, next_offset=1, **current)
    rejected_only = save_listing(ledger, nodes[2], [listing('3', 'Творог 200 г')], at(12), **current)
    generations = CatalogGenerations(ledger)
    for snapshot in (rejected, rejected_only):
        assert generations.finish_snapshot(snapshot, 'snapshot_boundary_changed')['status'] == 'quarantined'

    report = tree_progress(ledger, STORE['id'])
    entries = categories(report)
    assert entries[101]['snapshot_id'] == previous
    assert entries[101]['last_observed_at'] == at(6)
    assert entries[102]['state'] == 'not_read'
    assert report['category_counts'] == {'total': 4, 'read': 1, 'declared_count_matched': 1,
                                         'partial': 0, 'not_read': 3}
    assert report['observed_unique_variants'] == 1
    assert report['variant_coverage']['field_coverage']['price'] == {'confirmed': 1, 'total': 1}
    assert report['variant_coverage']['field_coverage']['availability'] == {'confirmed': 1, 'total': 1}

    menu_context = {'menu_sha256': digest, 'menu_first_observed_at': first_observed_at, 'sort': PRICE}
    checkpoints = batch_checkpoints(ledger, STORE, {node['id']: node for node in nodes}, menu_context,
                                    include_failed_heads=True)
    assert checkpoints[101]['id'] == rejected
    assert checkpoints[102]['id'] == rejected_only
    assert checkpoints[101]['snapshot_decision']['reason'] == 'snapshot_boundary_changed'


def test_progress_selects_latest_actual_window_and_separates_fields_and_union(history):
    ledger, at, start_at = history
    nodes = menu()
    digest, _ = record_menu(ledger, STORE, '1', nodes, at(1))
    current = {'digest': digest, 'menu_time': at(1)}

    start_at(11)
    earlier = save_listing(ledger, nodes[0], [listing('1', 'Молоко 100 мл')], at(12), **current)
    start_at(8)
    partial = save_listing(ledger, nodes[0], [listing('1', 'Молоко 100 мл')], at(15),
                           total=2, next_offset=1, **current)
    assert partial != earlier
    start_at(20)
    save_listing(ledger, nodes[1], [listing('1', '  Молоко 100 мл  '),
                                    listing('2', 'Творог 250 г')], at(21), **current)
    save_listing(ledger, nodes[2], [listing('1', 'Молоко 150 мл'),
                                    listing('3', 'Сыр в ассортименте', priced=False)], at(22), **current)

    # These listings look complete but never belong to the current branch menu.
    other_store = STORE | {'id': '669'}
    moved_store = STORE | {'address': 'Москва, Другая улица, 9'}
    start_at(25)
    save_listing(ledger, nodes[3], [listing('4', 'Сыр 150 г', other_store)], at(26),
                 store=other_store, **current)
    save_listing(ledger, nodes[3], [listing('4', 'Сыр 150 г', moved_store)], at(27),
                 store=moved_store, **current)
    save_listing(ledger, nodes[3], [listing('4', 'Сыр 150 г')], at(28), digest='f'*64, menu_time=at(1))
    save_listing(ledger, nodes[3], [listing('4', 'Сыр 150 г')], at(29))
    ledger.start('magnit', STORE, CHANNEL, 'price', 40, scope=CATEGORY_SCOPE, category=nodes[3],
                 menu_sha256=digest, menu_observed_at=at(1))

    before_read = ledger.path.read_bytes()
    report = tree_progress(ledger, STORE['id'])
    assert ledger.path.read_bytes() == before_read
    entries = categories(report)
    assert report['category_counts'] == {'total': 4, 'read': 3, 'declared_count_matched': 2,
                                         'partial': 1, 'not_read': 1}
    assert entries[100]['state'] == 'partial'
    assert entries[100]['snapshot_id'] == partial
    assert entries[100]['last_observed_at'] == at(15)
    assert entries[100]['source_expected_count'] == 2
    assert entries[100]['next_unread_offset'] == 1
    assert entries[101]['field_coverage']['price'] == {'confirmed': 2, 'total': 2}
    assert entries[101]['field_coverage']['working_photo'] == {'confirmed': 0, 'total': 2}
    assert entries[101]['freshness']['price']['fresh'] == 2
    assert entries[101]['freshness']['stock']['stale'] == 2
    assert entries[103]['state'] == 'not_read'
    assert entries[103]['source_expected_count'] is None
    assert report['observed_unique_skus'] == 3
    assert report['observed_unique_variants'] == 3
    assert report['overlapping_category_skus'] == 1
    assert report['conflicting_variant_skus'] == 1
    assert report['unknown_variant_skus'] == 1
    assert report['category_field_unknowns'] == {
        'scope': 'category_observations', 'observed_rows': 5,
        'missing': {'price': 1, 'availability': 1, 'exact_name': 5, 'working_photo': 5, 'nutrition': 5},
    }
    variants = report['variant_coverage']
    assert variants['field_coverage']['assortment'] == {'confirmed': 3, 'total': None, 'total_basis': 'unknown'}
    assert variants['field_coverage']['price'] == {'confirmed': 3, 'total': 3}
    assert variants['field_coverage']['availability'] == {'confirmed': 3, 'total': 3}
    assert variants['freshness']['stock']['stale'] == 3
    assert variants['freshness']['complete_cards'] == {'confirmed': 0, 'total': 3}
    assert report['independent_assortment_total'] is None
    assert report['full_assortment_verified'] is False
    assert report['physical_shelf_verified'] is False


def test_restored_menu_excludes_older_same_digest_observations(history):
    ledger, at, start_at = history
    nodes = menu()
    digest, _ = record_menu(ledger, STORE, '1', nodes, at(1))
    start_at(2)
    save_listing(ledger, nodes[1], [listing('1', 'Молоко 100 мл')], at(3),
                 digest=digest, menu_time=at(1))
    assert record_menu(ledger, STORE, '6', nodes, at(10))[0] != digest
    assert record_menu(ledger, STORE, '1', nodes, at(20)) == (digest, at(20))
    start_at(25)
    save_listing(ledger, nodes[2], [listing('2', 'Творог 250 г')], at(26),
                 digest=digest, menu_time=at(1))
    old_history = tree_progress(ledger, STORE['id'])
    assert old_history['category_counts']['read'] == 0
    assert old_history['menu_first_observed_at'] == at(20)

    start_at(30)
    latest = save_listing(ledger, nodes[1], [listing('3', 'Молоко 500 мл')], at(31),
                          digest=digest, menu_time=at(20))
    report = tree_progress(ledger, STORE['id'])
    assert categories(report)[101]['snapshot_id'] == latest
    assert report['observed_unique_skus'] == report['observed_unique_variants'] == 1


def test_menu_reports_fresh_quantity_terms_separately_from_comparable_prices(history):
    ledger, at, start_at = history
    nodes = menu()
    digest, first = record_menu(ledger, STORE, '1', nodes, at(1))
    menu_context = {'digest': digest, 'menu_time': first}
    start_at(11)
    fresh = listing('2', 'Творог 250 г', priced=False) | {'price_state': 'quantity_required'}
    expired = listing('3', 'Сыр 150 г', priced=False) | {'price_state': 'quantity_required'}
    missing = listing('4', 'Молоко 900 мл', priced=False)
    root = save_listing(ledger, nodes[0], [listing('1', 'Молоко 100 мл'), fresh, expired, missing],
                        at(12), **menu_context)
    save_listing(ledger, nodes[1], [fresh], at(14), **menu_context)
    for row, expires in ((fresh, at(7200)), (expired, at(60))):
        ledger.record_detail(root, row['sku'], {
            'state': 'verified', 'verified_name': row['name'],
            'conditional_price_observation': {
                'condition': 'от 2 шт по карте', 'minimum_quantity': 2, 'requires_loyalty': True,
                'advertised_price_rub': 70.0, 'minimum_total_rub': 140.0, 'valid_until': expires,
            },
        }, at(20))

    report = tree_progress(ledger, STORE['id'])
    observed = categories(report)
    assert observed[100]['field_coverage']['price'] == {'confirmed': 1, 'total': 4}
    assert observed[100]['conditional_price_coverage'] == {'confirmed': 1, 'total': 2, 'stale': 0, 'expired': 1}
    assert observed[100]['price_options'] == {
        'fresh_comparable_prices': 1, 'fresh_quantity_quotes': 1, 'without_fresh_price': 2,
    }
    assert observed[101]['price_options']['without_fresh_price'] == 1
    assert observed[102]['price_options'] is None
    assert report['observed_unique_skus'] == 4
    assert report['category_price_options'] == {
        'scope': 'category_observations',
        'fresh_comparable_prices': 1, 'fresh_quantity_quotes': 1, 'without_fresh_price': 3,
    }
    assert report['variant_coverage']['price_options'] == {
        'fresh_comparable_prices': 1, 'fresh_quantity_quotes': 1,
        'fresh_quantity_quotes_unknown_loyalty': 0, 'without_fresh_quote': 2,
    }


def test_variant_fields_withhold_tied_conflicts_and_shared_photos(history):
    ledger, at, start_at = history
    nodes = menu()
    digest, first = record_menu(ledger, STORE, '1', nodes, at(1))
    menu_context = {'digest': digest, 'menu_time': first}
    start_at(11)
    milk = listing('1', 'Молоко 100 мл')
    different = milk | {'offer': milk['offer'] | {'price_rub': 130.0}, 'availability': 'unavailable'}
    curd = listing('2', 'Творог 250 г')
    before = save_listing(ledger, nodes[0], [milk], at(12), **menu_context)
    conflict = save_listing(ledger, nodes[1], [different], at(12), **menu_context)
    other = save_listing(ledger, nodes[2], [curd], at(12), **menu_context)
    unknown = listing('3', 'Сыр 150 г', priced=False)
    save_listing(ledger, nodes[3], [unknown], at(12), **menu_context)
    photo = {'url':'https://images-foodtech.magnit.ru/test.webp', 'mime':'image/webp',
             'sha256':'a'*64, 'checked_at':at(13), 'state':'working'}
    nutrition = {'basis':'100g','kcal':60,'protein':3,'fat':3,'carbs':5}
    for ident, row in ((before, milk), (other, curd)):
        ledger.record_detail(ident, row['sku'], {'state':'verified', 'verified_name':row['name'],
                                                'nutrition':nutrition, 'photo_observation':photo}, at(13))
    ledger.record_detail(conflict, milk['sku'], {'state':'verified','verified_name':milk['name'],
                                                'nutrition':{'basis':'100g','kcal':80}}, at(13))

    report = tree_progress(ledger, STORE['id'])
    variants = report['variant_coverage']
    fields = variants['field_coverage']
    assert variants['conflicting_fields'] == {
        'identity': 0, 'price': 1, 'availability': 1, 'shared_photo': 2, 'nutrition': 1,
    }
    assert {field: fields[field]['confirmed'] for field in ('price','availability','exact_name','working_photo',
                                                            'nutrition','complete_card')} == {
        'price':1, 'availability':1, 'exact_name':2, 'working_photo':0, 'nutrition':1, 'complete_card':0,
    }
    assert fields['nutrition']['bases'] == {'100g':1, '100ml':0}

    # A later listing with no comparable price does not keep an older price fresh.
    start_at(20)
    latest = milk | {'price_state':'quantity_required','offer':None}
    fresh = save_listing(ledger, nodes[1], [latest], at(21), **menu_context)
    ledger.record_detail(fresh, '1', {'state':'verified','verified_name':milk['name'],
        'conditional_price_observation':{'condition':'Скидка от 2 шт','minimum_quantity':2,
            'requires_loyalty':None,'advertised_price_rub':80.0,'minimum_total_rub':160.0,'valid_until':at(7200)}},at(22))
    variants = tree_progress(ledger, STORE['id'])['variant_coverage']
    assert variants['conflicting_fields']['price'] == 0
    assert variants['field_coverage']['price'] == {'confirmed':1,'total':3}
    assert variants['price_options'] == {
        'fresh_comparable_prices':1,'fresh_quantity_quotes':0,
        'fresh_quantity_quotes_unknown_loyalty':1,'without_fresh_quote':1,
    }


def test_variant_fields_do_not_combine_conflicting_verified_barcodes(history):
    ledger, at, start_at = history
    nodes = menu()
    digest, first = record_menu(ledger, STORE, '1', nodes, at(1))
    start_at(11)
    item = listing('1', 'Молоко 100 мл')
    for node, code in zip(nodes, ('4600000000008', '4600000000015')):
        row = item | {'offer': item['offer'] | {'gtin':code, 'gtin_verified':True}}
        save_listing(ledger, node, [row], at(12), digest=digest, menu_time=first)
    report = tree_progress(ledger, STORE['id'])
    assert report['observed_unique_variants'] == 1
    assert report['variant_coverage']['conflicting_fields']['identity'] == 1
    assert report['variant_coverage']['field_coverage']['price'] == {'confirmed':0, 'total':1}


def test_late_different_tree_breaks_continuity_without_replacing_current_menu(history):
    ledger, at, start_at = history
    nodes = menu()
    digest, first = record_menu(ledger, STORE, '1', nodes, at(1))
    assert record_menu(ledger, STORE, '1', nodes, at(10)) == (digest, first)
    start_at(11)
    save_listing(ledger, nodes[1], [listing('1', 'Молоко 100 мл')], at(12),
                 digest=digest, menu_time=at(10), menu_first=first)
    assert tree_progress(ledger, STORE['id'])['category_counts']['read'] == 1

    late_digest, late_start = record_menu(ledger, STORE, '6', nodes, at(8))
    assert late_digest != digest
    assert late_start == at(8)
    report = tree_progress(ledger, STORE['id'])
    assert report['menu_sha256'] == digest
    assert report['menu_first_observed_at'] == report['menu_observed_at'] == at(10)
    assert report['category_counts']['read'] == 0
    assert record_menu(ledger, STORE, '1', nodes, at(15)) == (digest, at(10))

    start_at(16)
    save_listing(ledger, nodes[1], [listing('3', 'Молоко 500 мл')], at(17),
                 digest=digest, menu_time=at(15), menu_first=at(10))
    assert tree_progress(ledger, STORE['id'])['category_counts']['read'] == 1


def test_complete_menu_rows_never_prove_whole_store_or_shelf(history):
    ledger, at, start_at = history
    node = {'id': 101, 'title': 'Молоко', 'path': [{'id': 101, 'title': 'Молоко'}], 'child_ids': []}
    digest, _ = record_menu(ledger, STORE, '1', [node], at(1))
    start_at(2)
    save_listing(ledger, node, [], at(3), digest=digest)

    report = tree_progress(ledger, STORE['id'])
    assert report['category_counts'] == {'total': 1, 'read': 1, 'declared_count_matched': 1,
                                         'partial': 0, 'not_read': 0}
    assert report['categories'][0]['source_expected_count'] == 0
    assert report['independent_assortment_total'] is None
    assert report['full_assortment_verified'] is False
    assert report['physical_shelf_verified'] is False

    start_at(4)
    latest = save_listing(ledger, node, [listing('1', 'Молоко 100 мл')], at(5),
                          digest=digest, verify_variants=False)
    report = tree_progress(ledger, STORE['id'])
    assert report['categories'][0]['snapshot_id'] == latest
    assert report['categories'][0]['state'] == 'partial'


def test_batch_checkpoints_resume_actual_pages_without_reading_product_fields(history, monkeypatch):
    ledger, at, start_at = history
    _, milk, curd, cheese = nodes = menu()
    digest, first = record_menu(ledger, STORE, '1', nodes, at(1))
    current = {'digest': digest, 'menu_time': at(1), 'menu_first': first}
    contract = {'menu_sha256': digest, 'menu_observed_at': at(1), 'menu_first_observed_at': first, 'sort': PRICE}

    start_at(3)
    completed = save_listing(ledger, milk, [listing('1', 'Молоко 100 мл')], at(4), **current)
    decision = CatalogGenerations(ledger).finish_snapshot(completed)
    assert decision['status'] == 'unverified'

    # A later-created job can have an earlier actual observation.
    start_at(6)
    save_listing(ledger, curd, [listing('2', 'Творог 250 г')], at(7), **current)
    start_at(5)
    partial = save_listing(ledger, curd, [listing('3', 'Творог 400 г')], at(8),
                           total=4, next_offset=1, **current)
    start_at(9)
    save_listing(ledger, curd, [listing('4', 'Творог 500 г')], at(10), sort=POPULAR, **current)
    save_listing(ledger, cheese, [listing('5', 'Сыр 150 г')], at(11), **current)
    save_listing(ledger, curd, [listing('6', 'Творог 750 г')], at(12), digest=digest, menu_time=at(1))
    foreign = STORE | {'address': 'Москва, Другая улица, 9'}
    save_listing(ledger, curd, [listing('7', 'Творог 600 г', foreign)], at(13), store=foreign, **current)
    expected_listing = ledger.manifest(completed)['category_listing']
    before = ledger.path.read_bytes()

    def unsupported(*args, **kwargs):
        pytest.fail('A batch checkpoint must not load a full field manifest')

    monkeypatch.setattr(CatalogSnapshots, 'manifest', unsupported)
    checkpoints = batch_checkpoints(ledger, STORE, {101: milk, 102: curd}, contract)
    assert ledger.path.read_bytes() == before
    assert set(checkpoints) == {101, 102}
    assert checkpoints[101]['id'] == completed
    assert checkpoints[101]['snapshot_decision'] == decision
    assert checkpoints[101]['category_listing'] == expected_listing
    assert checkpoints[102]['id'] == partial
    assert checkpoints[102]['start'] == at(5)
    assert checkpoints[102]['end'] == at(8)
    assert checkpoints[102]['next_unread_offset'] == 1
    assert checkpoints[102]['reported_total'] == 4
    assert checkpoints[102]['menu_first_observed_at'] == first
    assert checkpoints[102]['snapshot_decision'] is None


def test_batch_checkpoints_ignore_old_epoch_after_digest_reappears(history):
    ledger, at, start_at = history
    nodes = menu()
    category = nodes[1]
    wanted = {category['id']: category}
    digest, old_epoch = record_menu(ledger, STORE, '1', nodes, at(1))
    start_at(2)
    save_listing(ledger, category, [listing('1', 'Молоко 100 мл')], at(3),
                 digest=digest, menu_time=at(1), menu_first=old_epoch)
    record_menu(ledger, STORE, '6', nodes, at(4))
    resumed_digest, new_epoch = record_menu(ledger, STORE, '1', nodes, at(5))
    assert resumed_digest == digest
    old_contract = {'menu_sha256': digest, 'menu_first_observed_at': old_epoch}
    with pytest.raises(ValueError, match='catalog_tree_changed'):
        batch_checkpoints(ledger, STORE, wanted, old_contract)
    new_contract = {'menu_sha256': digest, 'menu_first_observed_at': new_epoch}
    assert batch_checkpoints(ledger, STORE, wanted, new_contract) == {}
    with pytest.raises(ValueError, match='catalog_tree_changed'):
        batch_checkpoints(ledger, STORE, wanted, new_contract | {'menu_sha256': 'e'*64})
    with pytest.raises(ValueError, match='catalog_tree_changed'):
        batch_checkpoints(ledger, STORE | {'address': 'Москва, Другая улица, 9'}, wanted, new_contract)
    with pytest.raises(ValueError, match='catalog_tree_changed'):
        batch_checkpoints(ledger, STORE, wanted, new_contract | {'menu_observed_at': at(4)})
    with pytest.raises(ValueError, match='catalog_tree_changed'):
        batch_checkpoints(ledger, STORE, {category['id']: category | {'title': 'Другая категория'}}, new_contract)


def test_batch_checkpoint_supports_legacy_storage_without_decisions(history):
    ledger, at, start_at = history
    nodes = menu()
    category = nodes[1]
    digest, first = record_menu(ledger, STORE, '1', nodes, at(1))
    start_at(2)
    ident = save_listing(ledger, category, [], at(3), digest=digest, menu_time=at(1), menu_first=first)
    with closing(ledger.connect()) as db, db:
        db.execute('DROP TABLE deep_snapshot_decisions')

    checkpoint = batch_checkpoints(ledger, STORE, {category['id']: category},
                                   {'menu_sha256': digest, 'menu_first_observed_at': first})[category['id']]
    assert checkpoint['id'] == ident
    assert checkpoint['snapshot_decision'] is None
    assert checkpoint['category_listing']['declared_count_matched'] is True
    assert checkpoint['reported_total'] == checkpoint['unique_skus'] == 0
    entry = categories(tree_progress(ledger, STORE['id']))[category['id']]
    assert entry['snapshot_id'] == ident
    assert entry['state'] == 'declared_count_matched'
