import time

import pytest

from grocery.background_ozon import BackgroundOzon
from grocery.engine import Engine
from grocery.models import Offer, SearchRequest, SourceResult, now
from grocery.ozon_card_fields import delivery_batch
from tests.test_magnolia_category import category_api, continue_category


ADDRESS = 'Москва, Тестовая улица, дом 9 корпус 2'
WRONG_ADDRESS = 'Москва, Тестовая улица, дом 9 корпус 3'
SKUS = ['410001101', '410001102', '410001103', '410001104', '410001105', '410001106']
NUTRITION = {'basis': '100g', 'kcal': 45, 'protein': 3.2, 'fat': 0, 'carbs': 7}
SOURCE = 'ozon_fresh'


def search_request():
    return SearchRequest(query='молоко', sources=[SOURCE], location={
        'address': ADDRESS, 'latitude': 55.8, 'longitude': 37.7, 'radius_m': 200,
    })


def source_window(offset, following):
    stop = len(SKUS) if following is None else following
    packet = {
        'source': SOURCE, 'query': 'молоко', 'selected_address': ADDRESS, 'page': 1,
        'detail_offset': offset, 'next_page': None if following is None else 1,
        'next_detail_offset': following or 0, 'catalog_path': '/search/',
        'query_pagination_boundary': 'terminal', 'product_ids': SKUS,
        'processed_product_ids': SKUS[offset:stop], 'unresolved_product_ids': [],
    }
    return SourceResult(source=SOURCE, status='partial', read_method='native_browser', browser_evidence={
        'scope': 'delivery_search', 'selected_address': ADDRESS, 'pagination': [packet],
        'ozon_card_fields': {},
    })


def card(result, sku, name, nutrition, *, address=ADDRESS, url=None):
    fields = {
        'sku': sku, 'name': name, 'url': url or f'https://www.ozon.ru/product/{sku}/?miniapp=supermarket',
        'selected_address': address, 'observed_at': now(), 'nutrition': nutrition,
        'photo_candidates': [
            f'https://ir.ozone.ru/multimedia/{sku}.webp',
            f'https://example.invalid/{sku}.png',
        ],
    }
    result.browser_evidence['ozon_card_fields'][sku] = fields
    return fields


def price(fields, rubles, **changes):
    return Offer.model_validate({
        'id': fields['sku'], 'catalog_product_id': fields['sku'], 'source': SOURCE,
        'name': fields['name'], 'url': fields['url'], 'observed_at': fields['observed_at'],
        'price_rub': rubles, 'amount': 250, 'amount_unit': 'ml', 'fulfillment': 'delivery_candidate',
        'catalog_context_verified': True, 'catalog_verified_address': ADDRESS,
        **changes,
    })


def depths(engine):
    return [batch['depth'] for batch in engine.catalog_queue.batches() if batch['depth']]


@pytest.mark.asyncio
async def test_exact_fresh_fields_survive_reopen_and_continue(tmp_path, monkeypatch):
    req = search_request()
    initial = source_window(0, 3)
    a = card(initial, SKUS[0], 'Молоко 250 мл', NUTRITION)
    b = card(initial, SKUS[1], 'Молоко без цены 250 мл', {**NUTRITION, 'basis': '100ml'})
    wrong_address = card(initial, SKUS[2], 'Молоко другого адреса 250 мл', NUTRITION, address=WRONG_ADDRESS)
    unread = card(initial, SKUS[3], 'Молоко следующего окна 250 мл', NUTRITION)
    initial.offers = [price(a, 95), price(wrong_address, 6), price(unread, 12)]
    engine = Engine(tmp_path)
    try:
        engine._save_snapshot(req, [initial])
        first = depths(engine)[0]
        assert set(first['sku_card_observations']) == {SKUS[0], SKUS[1]}
        assert first['sku_card_observations'][SKUS[1]]['observed_at'] == b['observed_at']
        assert first['sku_card_observations'][SKUS[0]]['url'] == a['url']
        assert first['sku_card_observations'][SKUS[0]]['photo_candidates'] == a['photo_candidates'][:1]
        assert set(first['sku_prices']) == {SKUS[0]}
        assert first['sku_prices'][SKUS[0]]['price_rub'] == 95
    finally:
        await engine.transport.close()

    calls = []

    async def search(reader, request):
        state = reader.continuation_state
        calls.append((state['next_page'], state['next_detail_offset'], reader.verify_boundary))
        assert request.location.address == ADDRESS
        following = source_window(3, None)
        outside = card(following, SKUS[3], 'Коктейль 250 мл', {
            'basis': '100ml', 'kcal': 77, 'protein': 2.5, 'carbs': 10,
        })
        changed = card(following, SKUS[4], 'Молоко другой фасовки 250 мл', {**NUTRITION, 'basis': 'unknown'})
        not_fresh = card(following, SKUS[5], 'Молоко обычного Ozon 250 мл', NUTRITION,
                         url=f'https://www.ozon.ru/product/{SKUS[5]}/')
        following.catalog_price_evidence = [price(outside, 110)]
        following.offers = [price(changed, 25, name='Молоко другой фасовки 500 мл', amount=500),
                            price(not_fresh, 10)]
        return following

    monkeypatch.setattr(BackgroundOzon, 'search', search)
    reopened = Engine(tmp_path)
    try:
        async with category_api(reopened) as api:
            row, = reopened.catalog_queue.rows()
            before, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']
            assert before['catalog_field_coverage']['exact_name'] == {'confirmed': 2, 'total': 3}
            result = await continue_category(api, row)
            assert result['continuation']['pages_read'] == 1
            assert result['continuation']['stop_reason'] is None
            assert result['continuation']['cursor']['next_page'] is None
            summary, = (await api.get('/api/catalog-progress')).raise_for_status().json()['passes']

        assert calls == [(1, 3, True)]
        first_again, last = depths(reopened)
        assert first_again == first
        assert set(last['sku_card_observations']) == {SKUS[3], SKUS[4]}
        assert set(last['sku_prices']) == {SKUS[3]}
        assert last['sku_prices'][SKUS[3]]['price_rub'] == 110
        assert summary['scope'] == 'delivery_search' and summary['channel'] == 'delivery_catalog'
        assert summary['total'] is None and summary['percent'] is None and summary['complete'] is False
        assert summary['end_reached'] is True and summary['full_assortment_verified'] is False
        assert summary['physical_shelf_verified'] is False
        fields = summary['catalog_field_coverage']
        assert fields['price'] == {'confirmed': 2, 'total': 6}
        assert fields['availability'] == {'confirmed': 0, 'total': 6}
        assert fields['exact_name'] == {'confirmed': 4, 'total': 6}
        assert fields['nutrition'] == {'confirmed': 2, 'total': 6, 'bases': {'100g': 1, '100ml': 1}}
        assert fields['published_photo_links'] == {'confirmed': 4, 'total': 6}
        assert fields['working_photo'] == fields['complete_card'] == {'confirmed': 0, 'total': 6}
        assert summary['ozon_card_observations']['nutrition_partial'] == 1
        assert 'sku_card_observations' not in summary
    finally:
        await reopened.transport.close()


@pytest.mark.parametrize('fault', ['cached', 'wrong_reader', 'wrong_slice', 'wrong_address', 'bad_timestamp'])
def test_fresh_card_admission_rejects_unscoped_window(fault):
    result = source_window(0, 2)
    fields = card(result, SKUS[0], 'Молоко 250 мл', NUTRITION)
    result.offers = [price(fields, 90)]
    state = result.browser_evidence['pagination'][0].copy()
    if fault == 'cached':
        result.cache_hit = True
    elif fault == 'wrong_reader':
        result.read_method = 'agent_browser'
    elif fault == 'wrong_slice':
        state['processed_product_ids'] = SKUS[1:3]
        result.browser_evidence['pagination'] = [state.copy()]
    elif fault == 'wrong_address':
        result.browser_evidence['selected_address'] = WRONG_ADDRESS
    elif fault == 'bad_timestamp':
        fields['observed_at'] = '2020-01-01T00:00:00+00:00'
    assert delivery_batch(search_request(), state, result, time.time()) == ({}, {}, set())
