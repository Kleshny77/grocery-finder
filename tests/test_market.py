from datetime import datetime, timedelta, timezone

import pytest

from grocery.market import attach_market, identity, price_row
from grocery.models import Offer, Store


def offer(source, channel, price, *, scope='nearby_catalog', fulfillment='pickup'):
    return Offer(id=source+':cake', source=source, sales_channel=channel,
        name='Торт Наполеон 900 г', gtin='4006381333931', gtin_verified=True,
        amount=900, amount_unit='g', price_rub=price,
        fulfillment=fulfillment, store_context_verified=True,
        store=Store(id=source+':shop', name=source, address='Москва, Тестовая улица, 1',
                    latitude=55.8, longitude=37.7, distance_m=100),
        metrics={'access_group':scope})


@pytest.mark.parametrize('scope', [None, 'store', 'nearby_catalog', 'address', 'address_catalog'])
def test_preorder_is_not_a_shelf_or_ordinary_pickup_price_baseline(scope):
    preorder = offer('u_palycha', 'palych_pickup_preorder', 80, scope=scope)
    shelf = offer('magnit', 'magnit_in_store', 90, scope=scope)
    other_shelf = offer('pyaterochka', 'direct', 100, scope=scope)
    pickup = offer('lenta', 'lenta_online_pickup', 110, scope=scope)
    other_pickup = offer('magnolia', 'direct', 120, scope=scope)
    rows = [preorder, shelf, other_shelf, pickup, other_pickup]
    assert len({identity(row) for row in rows}) == 1

    comparisons = attach_market(rows)

    assert preorder.metrics['market']['status'] == 'no_exact_current_match'
    assert preorder.metrics['market']['other_chain_min_rub'] is None
    assert preorder.metrics['market']['other_chain_count'] == 0
    assert preorder.metrics['market']['cheapest_alternative'] is None
    assert shelf.metrics['market']['other_chain_min_rub'] == 100
    assert other_shelf.metrics['market']['other_chain_min_rub'] == 90
    assert pickup.metrics['market']['other_chain_min_rub'] == 120
    assert other_pickup.metrics['market']['other_chain_min_rub'] == 110
    assert len(comparisons) == 2
    assert {frozenset(row['source'] for row in group['prices']) for group in comparisons} == {
        frozenset({'magnit', 'pyaterochka'}), frozenset({'lenta', 'magnolia'})}
    assert all(group['access_group'] == scope for group in comparisons)


def test_legacy_channels_keep_existing_comparison_without_crossing_access_scopes():
    legacy = offer('magnit', 'direct', 90, scope='store')
    shelf = offer('pyaterochka', 'direct', 100, scope='store')
    address = offer('dixy', 'direct', 10, scope='address', fulfillment='delivery_candidate')
    stale = offer('bristol', 'direct', 5, scope='store')
    stale.observed_at = (datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()

    comparisons = attach_market([legacy, shelf, address, stale])

    assert len(comparisons) == 1
    assert legacy.metrics['market']['other_chain_min_rub'] == 100
    assert shelf.metrics['market']['other_chain_min_rub'] == 90
    assert address.metrics['market']['status'] == stale.metrics['market']['status'] == 'no_exact_current_match'


def test_address_catalog_comparison_keeps_delivery_channels_together():
    first = offer('ozon_fresh', 'direct', 90, scope='address_catalog', fulfillment='delivery_candidate')
    second = offer('vkusvill', 'direct', 100, scope='address_catalog', fulfillment='delivery_candidate')
    comparisons = attach_market([first, second])
    assert len(comparisons) == 1 and comparisons[0]['access_group'] == 'address_catalog'
    assert first.metrics['market']['other_chain_min_rub'] == 100


@pytest.mark.parametrize('condition', [None, 'Предзаказ с получением завтра; наличие для покупки сразу не подтверждено.'])
def test_compact_price_row_keeps_current_price_condition(condition):
    original = offer('u_palycha', 'palych_pickup_preorder', 80)
    original.price_condition = condition
    before = original.model_dump()

    compact = price_row(original)

    assert compact['price_condition'] == condition
    assert compact['sales_channel'] == 'palych_pickup_preorder'
    assert compact['price_rub'] == 80 and compact['observed_at'] == original.observed_at
    assert original.model_dump() == before
