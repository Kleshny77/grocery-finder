"""Regressions from real chat searches; no retailer requests or browser launches."""
import httpx
import pytest
from pydantic import ValidationError

from grocery.models import Offer, QuantityPromotion, SearchRequest, Store
from grocery.ranking import rank


def product(sku='a', branch='near', price=30, **changes):
    return Offer.model_validate({
        'id': sku, 'source': 'magnit', 'name': 'Йогурт 150г',
        'price_rub': price, 'amount': 150, 'amount_unit': 'g',
        'fulfillment': 'pickup', 'store_context_verified': True,
        'store': Store(id=branch, name='Магнит', address=f'Москва, {branch}', distance_m=500),
        'observed_at': '2026-11-15T12:00:00+00:00', **changes,
    })


@pytest.mark.asyncio
async def test_top_100_reaches_http_and_both_mcp_entries_without_store_calls(monkeypatch):
    from grocery import proxy, server

    requests = []
    async def start(request, **kwargs):
        requests.append(request)
        return {'limit': request.limit, 'groups': {}}
    monkeypatch.setattr(server.jobs, 'start', start)
    monkeypatch.setattr(proxy, 'ensure_server', lambda: None)
    client_type = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, 'AsyncClient', lambda **kwargs: client_type(
        transport=httpx.ASGITransport(app=server.app), **kwargs))

    assert (await proxy.search_groceries('йогурт', limit=100))['limit'] == 100
    assert (await server.search_groceries('йогурт', limit=100))['limit'] == 100
    assert len(requests) == 2
    for module in (proxy, server):
        tool = next(t for t in await module.mcp.list_tools() if t.name == 'search_groceries')
        limit = tool.inputSchema['properties']['limit']
        assert limit['minimum'] == 1 and limit['maximum'] == 100
    with pytest.raises(ValidationError):
        SearchRequest(query='йогурт', limit=101)


def test_100_distinct_products_survive_many_cheaper_branch_duplicates():
    duplicates = [product(branch=str(i), price=10) for i in range(60)]
    rest = [product(sku=str(i), price=20+i) for i in range(99)]
    result = rank(duplicates + rest, SearchRequest(query='йогурт', mode='price', limit=100))
    assert len(result['groups']['nearby_catalog']) == 100
    assert result['group_counts']['nearby_catalog'] == 159
    assert result['group_distinct_counts']['nearby_catalog'] == 100
    assert len(result['groups']['nearby_catalog'][0].metrics['store_prices']) == 60
    assert 'store_prices' not in duplicates[0].metrics


def test_each_branch_keeps_its_own_price_time_stock_and_url():
    cheap = product(branch='far', price=30, stock=2, availability='confirmed',
                    url='https://example.test/cheap')
    expensive = product(branch='near', price=50, stock=None, cache_hit=True,
                        observed_at='2026-11-15T11:00:00+00:00', url='https://example.test/near')
    result = rank([expensive, cheap], SearchRequest(query='йогурт', mode='price', limit=1))
    selected, = result['groups']['nearby_catalog']
    assert selected.store.id == 'far' and selected.price_rub == 30
    branches = {r['store']['id']: r for r in selected.metrics['store_prices']}
    assert branches['near']['price_rub'] == 50 and branches['near']['stock'] is None
    assert branches['near']['observed_at'] == expensive.observed_at and branches['near']['cache_hit']
    assert branches['far']['url'] == cheap.url and branches['far']['stock'] == 2


def test_dedup_keeps_pack_channel_chain_and_purchase_conditions_separate():
    base = product()
    rows = [base,
            base.model_copy(update={'amount': 300}),
            base.model_copy(update={'source': 'lenta'}),
            base.model_copy(update={'sales_channel': 'edadeal'}),
            base.model_copy(update={'requires_loyalty': True}),
            base.model_copy(update={'catalog_product_id': 'different'})]
    result = rank(rows, SearchRequest(query='йогурт', allow_loyalty=True))
    assert result['group_distinct_counts']['nearby_catalog'] == len(rows)


@pytest.mark.parametrize('condition', ['ordinary', 'loyalty', 'multibuy'])
def test_cheaper_ordinary_branch_suppresses_more_expensive_advertised_deal(condition):
    cheap = product(branch='ordinary', price=30)
    sale = product(branch='sale', price=40, regular_price_rub=100)
    if condition == 'loyalty':
        sale.requires_loyalty = True
    if condition == 'multibuy':
        sale.price_rub = 100
        sale.quantity_promotion = QuantityPromotion(price_rub=40, minimum_quantity=2, condition='от 2 шт')
    result = rank([sale, cheap], SearchRequest(query='йогурт', quantity=2, allow_loyalty=True))
    assert result['winners']['price']['kg'].price_rub == 30
    assert result['discount_offers'] == [] and result['distinct_discount_count'] == 0


def test_equal_ordinary_price_does_not_remove_real_sale_or_fabricate_old_price():
    sale = product(branch='sale', price=30, regular_price_rub=60)
    ordinary = product(branch='ordinary', price=30)
    result = rank([ordinary, sale], SearchRequest(query='йогурт'))
    deal, = result['discount_offers']
    assert deal['store']['id'] == 'sale' and deal['regular_price_rub'] == 60
    assert {s['id'] for s in deal['same_price_stores']} == {'sale', 'ordinary'}


@pytest.mark.parametrize('query,real,unrelated', [
    ('креветки', 'Креветки Королевские 800г', 'Паста Фиш-мусс с креветками 140г'),
    ('креветки', 'Креветка Aurora 400г', 'Сыр творожный с креветками 140г'),
    ('тунец', 'Тунец Fortuna рубленый в собственном соку 185г', 'Риет из тунца 100г'),
    ('тунец', 'Филе тунца отварное в желе 200г', 'Каша гречневая с филе тунца 170г'),
    ('клубника', 'Клубника замороженная 300г', 'Йогурт клубника 290г'),
    ('клубника', 'Клубника замороженная 300г', 'Продукт йогуртный с соком клубники Нежный 100г'),
    ('клубника', 'Клубника замороженная 300г', 'Биотворог ТЕМА с клубникой и бананом 95г'),
    ('клубника', 'Клубника замороженная 300г', 'Кисломолочный продукт Актимуно Клубника 95г'),
    ('клубника', 'Клубника замороженная 300г', 'Маршмеллоу ZERFER клубника-ваниль 90г'),
    ('клубника', 'Клубника замороженная 300г', 'Морс клубника вишня и смородина 500мл'),
    ('малина', 'Малина замороженная 300г', 'Малина в белом шоколаде 130г'),
])
def test_ingredient_products_do_not_displace_the_requested_food(query, real, unrelated):
    result = rank([product(name=real), product(sku='wrong', name=unrelated, price=1)],
                  SearchRequest(query=query, mode='price'))
    assert result['matched_offers'] == 1
    assert result['winners']['price']['kg'].name == real


@pytest.mark.parametrize('query,name', [
    ('паста с тунцом', 'Паста с тунцом 140г'),
    ('креветки в панировке', 'Креветки в панировке 300г'),
    ('малина в шоколаде', 'Малина в шоколаде 130г'),
])
def test_explicit_processed_food_query_still_works(query, name):
    assert rank([product(name=name)], SearchRequest(query=query))['matched_offers'] == 1
