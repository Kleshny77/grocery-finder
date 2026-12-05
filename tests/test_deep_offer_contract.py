from datetime import datetime, timedelta, timezone

import pytest

from grocery.deep_acceptance import render, render_shared
from grocery.discounts import apply_quantity_promotion, checkout_prices, distinct_offers
from grocery.live_product import parse_branch
from grocery.magnit_scan import snapshot_row
from grocery.models import Nutrition, Offer, SearchRequest, Store
from grocery.normalize import finalize_offer
from grocery.offer_state import observation
from grocery.product_identity import offer_identity, same_product
from grocery.ranking import metrics, rank
from grocery.shopping import Need, Reference, package_cost


STORE = Store(id='1', name='Магнит', address='Москва, тест 1', distance_m=50)
AT = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
STAMP = AT.isoformat()
OLDER = (AT - timedelta(minutes=10)).isoformat()


def product(name, **changes):
    values = dict(id='123', source='magnit', sales_channel='magnit_in_store',
                  name=name, price_rub=100, store=STORE, stock=5,
                  store_context_verified=True, fulfillment='pickup', observed_at=STAMP)
    return finalize_offer(Offer(**(values | changes)))


def need(item, amount, unit):
    return Need(reference=Reference(source=item.source, offer_id=item.id, store_id=item.store.id),
                amount=amount, unit=unit)


@pytest.mark.parametrize('label,small,large,unit', [
    ('Яйца C1', 10, 15, 'шт'),
    ('Творог Простоквашино 5%', 180, 200, 'г'),
])
def test_reused_sku_never_combines_different_pack_sizes(label, small, large, unit):
    first = product(f'{label} {small} {unit}', catalog_product_id='123')
    second = product(f'{label} {large} {unit}', catalog_product_id='123')
    assert not same_product(first, second)
    assert distinct_offers([first, second], 10)[1] == 2
    assert (first.amount, second.amount) == (small, large)
    assert first.unit_price > second.unit_price
    if unit == 'шт':
        assert first.unit_price == 10 and second.unit_price == 6.67


def test_product_trade_item_sku_and_branch_identity():
    original = product('Творог Простоквашино 5% 200 г', gtin='4600000000001', gtin_verified=True,
                       catalog_product_id='123', package_revision='rev1')
    branch = original.model_copy(update={'store': STORE.model_copy(update={'id':'2'})})
    pickup = original.model_copy(update={'sales_channel':'online_pickup'})
    cross_chain = original.model_copy(update={'source':'lenta', 'catalog_product_id':'other'})
    revised = original.model_copy(update={'package_revision':'rev2'})
    assert offer_identity(original)['listing'] != offer_identity(branch)['listing']
    assert offer_identity(original)['listing'] != offer_identity(pickup)['listing']
    assert offer_identity(original)['retailer_sku'] == offer_identity(branch)['retailer_sku']
    assert same_product(original, cross_chain) and not same_product(original, revised)
    assert not same_product(original, original.model_copy(update={'gtin':'4600000000002'}))
    generic = product('Творог мягкий классический 200 г')
    assert not same_product(generic, generic.model_copy(update={'id':'different'}))


@pytest.mark.parametrize('source', ['pyaterochka', 'ozon_fresh'])
def test_native_sku_keeps_old_selection_for_the_same_channel_and_variant(source):
    old = product('Творог мягкий классический 200 г', source=source, sales_channel='direct')
    current = old.model_copy(update={'catalog_product_id': old.id})
    assert same_product(old, current)
    assert not same_product(old, current.model_copy(update={'sales_channel':'edadeal'}))
    assert not same_product(old, current.model_copy(update={'amount':180}))


def test_weighted_magnit_card_and_386g_purchase_use_the_rate_per_kg():
    raw = {'id':'123', 'storeCode':'1', 'name':'Батат', 'quantity':10, 'price':3600,
           'weighted':{'isWeighted':True, 'unitLabel':'1 кг', 'unitPrice':35999}}
    row = parse_branch(raw, '123', STORE, '1', observed_at=STAMP)
    item = Offer.model_validate(row['offer'])
    assert row['status'] == 'priced' and row['availability'] == 'available'
    assert item.price_basis == 'kg' and item.unit_price == pytest.approx(359.99)
    req = SearchRequest(query='батат')
    quote = package_cost(item, need(item, 386, 'g'), req)
    assert quote['total_rub'] == 138.96 and quote['packages'] is None
    assert package_cost(item, need(item, 386, 'ml'), req) is None
    assert metrics(item, req)['goods_total_rub'] is None
    assert checkout_prices(item.model_dump(), 1)['total_rub'] is None
    raw['weighted'].pop('unitLabel')
    evidence = snapshot_row(raw, STORE, '1', STAMP)
    assert evidence['price_state'] == 'unsupported_price_basis'
    assert evidence['availability'] == 'available' and evidence['stock_observed_at'] == STAMP


def test_net_and_drained_herring_and_matching_nutrition_basis():
    item = product('Сельдь, масса нетто 200 г, масса без заливки 140 г',
                   nutrition=Nutrition(basis='100g', mass_scope='edible', protein=20, kcal=160))
    result = metrics(item, SearchRequest(query='сельдь'))
    assert item.amount == 200 and item.edible_amount_g == 140
    assert item.unit_price == 500 and result['edible_unit_price_rub_kg'] == 714.29
    assert result['package_kcal'] == 224 and result['rub_per_25g_protein'] == 89.29
    unknown = product('Сельдь, масса нетто 200 г', nutrition=item.nutrition)
    assert metrics(unknown, SearchRequest(query='сельдь'))['rub_per_25g_protein'] is None
    assert product('Сельдь, масса без заливки 140 г').amount is None


def test_price_options_preserve_terms_and_ignore_bank_personal_and_expired_rates():
    row = product('Молоко 900 мл', price_rub=79.99, regular_price_rub=99.99,
                  bank_price_rub=50, bank_price_condition='Оплата картой банка').model_dump()
    row['quantity_promotion'] = {'price_rub':69.99, 'minimum_quantity':2,
                                 'condition':'От 2 по карте', 'requires_loyalty':True,
                                 'valid_until':(AT + timedelta(hours=1)).isoformat()}
    quote = checkout_prices(row, 2, at=AT)
    assert quote['total_rub'] == 139.98
    assert quote['best_unit_rub'] == 69.99 and checkout_prices(row, 1, at=AT)['unit_rub'] == 79.99
    without_card = checkout_prices(row, 2, at=AT, allow_loyalty=False)
    assert without_card['best_unit_rub'] == 79.99 and not without_card['applies']
    assert {option['kind'] for option in quote['price_options']} == {
        'promotion', 'multi_buy', 'crossed_out_reference', 'bank'}
    assert all(option['channel']=='magnit_in_store' and option['observed_at']==STAMP
               and option['amount']==900 for option in quote['price_options'])
    assert checkout_prices(row | {'requires_loyalty': True}, 1, at=AT, allow_loyalty=False)['unit_rub'] is None
    assert checkout_prices(row | {'price_audience':'personal'}, 2, at=AT)['best_unit_rub'] is None
    assert checkout_prices(row | {'price_valid_until':OLDER}, 1, at=AT)['unit_rub'] is None
    assert observation(row | {'price_valid_until':OLDER, 'quantity_promotion':None}, 'refreshed',
                       as_of=AT)['state'] == 'price_unconfirmed'
    assert rank([Offer.model_validate(row | {'price_audience':'personal'})],
                SearchRequest(query='молоко', allow_loyalty=True))['excluded_offers'] == 1


def test_multi_buy_keeps_both_the_original_reference_and_the_single_pack_price():
    row = product('Молоко 900 мл', price_rub=79.99, regular_price_rub=119.99).model_dump()
    row['quantity_promotion'] = {'price_rub':69.99, 'minimum_quantity':2, 'condition':'От 2 по карте',
                                 'requires_loyalty':True}
    item = Offer.model_validate(row)
    result = apply_quantity_promotion(item, SearchRequest(query='молоко', quantity=2, allow_loyalty=True))
    quote = checkout_prices(result.model_dump(), 2)
    assert quote['reference_rub'] == 119.99 and quote['best_discount_percent'] == 41.7
    assert quote['single_unit_rub'] == 79.99
    assert checkout_prices(result.model_dump(), 2, allow_loyalty=False)['total_rub'] == 159.98


def test_stock_has_its_own_age_and_partial_search_never_proves_absence():
    item = product('Творог 200 г', stock=0, stock_observed_at=OLDER,
                   stock_evidence='store_response').model_dump()
    stale_stock = observation(item, 'refreshed', as_of=AT)
    assert stale_stock['price_fresh'] and stale_stock['availability_observation'] == {
        'state':'unknown', 'observed_at':OLDER, 'evidence':'store_response', 'reported_state':'unavailable'}
    fresh_stock = item | {'stock_observed_at':STAMP, 'observed_at':OLDER, 'price_is_reference_only':True}
    assert observation(fresh_stock, 'unavailable', as_of=AT)['state'] == 'unavailable'
    for failure in ('sku_not_in_results', 'product_page_missing', 'network_blocked'):
        evidence = observation(fresh_stock, failure, as_of=AT)
        assert evidence['state'] == 'unread' and evidence['availability_observation']['state'] == 'unknown'
    unverified = fresh_stock | {'store_context_verified':False}
    assert observation(unverified, 'refreshed', as_of=AT)['availability_observation']['state'] == 'unknown'


def test_acceptance_repeats_bytes_and_rejects_an_invalid_complete_manifest():
    manifest = dict(id='fixture', store_id='sample', channel='magnit_in_store', start=STAMP, end=STAMP,
                    reported_total=2, unique_skus=1, price_states={'priced':1}, pages=1,
                    availability_observed_skus=1, nutrition_observed_skus=0, missing_category_count=1,
                    gaps=[dict(offset=0, expected=2, received=1, reason='source_short_page')],
                    duplicate_rows=0, source_limited=False, source_revision=None, reached_tail=True,
                    category_tree_observed=False, published_catalog_complete=False,
                    shelf_assortment_complete=False, shelf_reference='independent_reference_missing')
    journal = [{'snapshot_id':'fixture', 'sku':'2', 'query':'батат', 'state':'not_observed_in_snapshot'}]
    basket = {'cases':[{'query':'батат', 'matched_two_branches':[]}], 'with_two_branch_sample':0}
    baseline = {'measured_at':STAMP, 'zones':{}}
    report = render([manifest], journal, basket, baseline).encode()
    assert report == render([manifest], journal, basket, baseline).encode()
    assert b'not_observed_in_snapshot' in report and b'0 / 2' in report
    assert 'не измерено' in report.decode()
    with pytest.raises(ValueError, match='inconsistent completeness'):
        render([manifest | {'published_catalog_complete':True}], journal, basket, baseline)
    promotion = manifest | {'reported_total':1, 'reported_totals':[1], 'source_revision':'v1', 'gaps':[],
                            'level':'promotion_feed', 'published_catalog_complete':True}
    with pytest.raises(ValueError, match='inconsistent completeness'):
        render([promotion], journal, basket, baseline)
    with pytest.raises(ValueError, match='shelf reconciliation'):
        claim = manifest | {'shelf_assortment_complete':True, 'shelf_reference':'independent_reference_needs_reconciliation'}
        render([claim], journal, basket, baseline)


def test_shareable_acceptance_keeps_unknown_counts_and_omits_raw_metadata():
    manifest = dict(id='private-snapshot', source='magnit', store_id='private-branch',
                    channel='magnit_in_store', start=STAMP, end=STAMP, source_revision='private-revision',
                    reported_total=None, unique_skus=1, price_states={'priced':1}, pages=1,
                    verified_priced_skus=1, availability_observed_skus=0, nutrition_observed_skus=0,
                    missing_category_count=0, category_tree_observed=True, duplicate_rows=0,
                    gaps=[dict(offset=40, expected=40, received=0, reason='not_requested')],
                    categories=[dict(category='private-category', expected=None, observed_unique_skus=1)],
                    address='private-address', coordinates=[55.77, 37.65], session='private-session',
                    source_limited=False, reached_tail=False, published_catalog_complete=False,
                    shelf_assortment_complete=False, shelf_reference='independent_reference_missing')
    journal = [{'snapshot_id':'private-snapshot', 'query':'private-query', 'sku':'private-sku',
                'state':'not_observed_in_snapshot', 'receipt_id':'private-receipt'}]
    basket = {'cases':[{'query':'private-basket', 'matched_two_branches':[]}], 'with_two_branch_sample':0}
    baseline = {'measured_at':STAMP, 'zones':{'private-zone':{'mandatory_branches':2,
                                                            'branches_with_dated_price':1,
                                                            'branches_with_price_last_24h':0}}}
    observed = {'attempted_skus':1, 'category_observed_skus':1, 'full_kbju_skus':0}
    legacy_report = render_shared([manifest | {'detail_observations':observed}], journal, basket, baseline)
    assert 'Карточки с категориями: 1 / 1' in legacy_report
    details = observed | {'category_missing_after_enrichment_skus':0, 'unresolved_conflict_skus':1,
                          'unresolved_category_conflict_skus':1, 'unresolved_nutrition_conflict_skus':0,
                          'full_kbju_without_conflicts_skus':0}
    report = render_shared([manifest | {'detail_observations':details}], journal, basket, baseline)
    assert 'Карточки с полным КБЖУ: 0 / 1' in report
    assert 'SKU без категории после чтения карточек: 0' in report
    assert 'SKU с открытыми расхождениями: 1' in report
    assert 'Полный КБЖУ без открытых расхождений: 0 / 1' in report
    assert 'private-' not in report and '55.77' not in report
    assert 'филиал 1 · канал 1' in report and 'Категория 1: 1 / ?' in report
    assert 'С сопоставимой ценой: 1 / ?' in report and '0 / 40 (страница не запрошена)' in report
    assert 'Полнота опубликованного каталога подтверждена: нет' in report
    assert '0 / 2' in report and '13:00:00 МСК' in report

    from grocery.catalog_fields import catalog_field_coverage

    coverage = catalog_field_coverage(['1'],price=['1'],availability=['1'],nutrition={'1':'100g'},
                                      exact_name=['1'],working_photo=['1'])
    reconciled = {'confirmed':0,'total':1,'bases':{'100g':0,'100ml':0},
                  'complete_card':{'confirmed':0,'total':1},'note':'private-conflict'}
    verified = manifest | {'field_coverage':coverage,'nutrition_evidence':reconciled}
    for export in (render,render_shared):
        complete = export([verified],journal,basket,baseline)
        assert 'Точное название варианта · 1 / 1' in complete
        assert 'Рабочее фото · 1 / 1' in complete
        assert 'Полное КБЖУ · 0 / 1' in complete
        assert 'Все пять полей · 0 / 1' in complete
        for field, value, reason in (
            ('price',{'confirmed':1,'total':2},'field_coverage_total'),
            ('nutrition',{'confirmed':1,'total':1,'bases':{'100g':1,'100ml':1}},'nutrition_bases'),
            ('complete_card',{'confirmed':0,'total':1},'complete_card_count'),
        ):
            broken = verified | {'field_coverage':coverage | {field:value}}
            with pytest.raises(ValueError,match=reason):
                export([broken],journal,basket,baseline)
    assert 'private-' not in render_shared([verified],journal,basket,baseline)
