from datetime import datetime, timedelta, timezone

import pytest

from grocery.bristol import Bristol
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.models import SearchRequest
from grocery.price_history import key
from test_bristol_resume import continue_bristol


PARENT = {'id': 364, 'name': 'Для детей', 'slug': 'dlya-detey-364'}
CHILDREN = {367: 'Детское питание', 368: 'Игрушки', 477: 'Кондитерские изделия'}
STORE = {
    'number': '10000000-0000-4000-8000-000000000001', 'id': 990001, 'community_id': 12,
    'name': 'Москва, Тестовая улица, 9', 'lat': 55.8, 'lon': 37.75, 'store_status': 'opened',
}
HEAD = [str(sku) for sku in range(3001, 3025)]
TAIL = ['3025', '3026']
HIDDEN = '3002'
SIBLING_HEAD = [str(sku) for sku in range(4001, 4025)]


class BristolChildrenAPI:
    def __init__(self, *, toy_on_tail):
        self.calls = []
        self.resumed = False
        self.toy_on_tail = toy_on_tail

    async def read(self, path, **params):
        if path == '/api/v3/shops/by_square':
            return {'shops': [STORE]}
        if path == '/api/v2/shops/990001':
            return {'shop': STORE}
        if path == '/api/v2/regular/catalog/categories':
            assert params == {'consumer': 'website', 'shop_number': STORE['number']}
            return {'regular_categories': [
                PARENT, {'id': 135, 'name': 'Молочные продукты, сыр, яйца', 'slug': 'molochnye-135'},
            ]}
        assert path == '/api/v3/products'
        child, page = params['subcategory_list'], params['page']
        assert params == {'shop_number': STORE['number'], 'community_id': STORE['community_id'],
                          'category_id': 364, 'subcategory_list': child, 'page': page, 'count': 24}
        self.calls.append((child, page))
        ids = {(367, 1): HEAD, (367, 2): TAIL, (477, 1): SIBLING_HEAD}[(child, page)]
        rows = []
        for sku in ids:
            tags = [str(child)]
            if sku == TAIL[-1] and self.toy_on_tail:
                tags.append('368')
            prices = {'regular_price': 213 if self.resumed and page == 1 else 75}
            if sku == HIDDEN:
                prices = {'type': 'one_price_yellow_to', 'price_to': 77, 'regular_price': 99}
            rows.append({'id': int(sku), 'name': f'{CHILDREN[child]} {sku} 100 г',
                         'prices': prices, 'categories': tags, 'sale_permission': True,
                         'remnants_amount': 3, 'shops_count': 92})
        return {
            'category_name': PARENT['name'],
            'breadcrumbs': [{'url': '/', 'name': 'Главная'}, {'url': '/catalog', 'name': 'Каталог'},
                            {'url': '/category/364', 'name': PARENT['name']}],
            'filters': [{'filter_by': 'subcategory_list',
                         'items': [{'id': ident, 'name': title} for ident, title in CHILDREN.items()]}],
            'promo_products': rows,
        }


def request_category(child):
    return SearchRequest(query=f'категория {child}', sources=['bristol'], per_source_limit=10,
                         location={'address': STORE['name'], 'latitude': STORE['lat'], 'longitude': STORE['lon'],
                                   'radius_m': 100, 'source': 'test'})


@pytest.mark.asyncio
@pytest.mark.parametrize('toy_on_tail', [False, True], ids=['natural-end', 'toy-tag-rejected'])
async def test_bristol_resumes_one_child_without_changing_sibling_prices(tmp_path, monkeypatch, toy_on_tail):
    fixture = BristolChildrenAPI(toy_on_tail=toy_on_tail)
    observed = datetime.now(timezone.utc)
    original_stamp = (observed - timedelta(seconds=30)).isoformat()
    resumed_stamp = observed.isoformat()

    async def api(self, path, **params):
        return await fixture.read(path, **params)

    async def with_worker(self, operation, *, ready_timeout=55):
        return await operation()

    monkeypatch.setattr(Bristol, 'api', api)
    monkeypatch.setattr(Bristol, 'with_worker', with_worker)
    monkeypatch.setattr('grocery.bristol.now', lambda: resumed_stamp if fixture.resumed else original_stamp)

    engine = Engine(tmp_path)
    try:
        first_keys = set()
        for child, one_page in ((367, HEAD), (477, SIBLING_HEAD)):
            response = await engine.search(request_category(child))
            source, = engine._get_snapshot(response['search_id']).results
            offers = {item.catalog_product_id: item for item in source.catalog_price_evidence}
            assert offers.keys() == set(one_page) - {HIDDEN}
            first_keys.add(key(offers[one_page[0]]))
            assert all(offer.store_context_verified and offer.store.id == STORE['number']
                       and offer.metrics['catalog_read']['category_id'] == child
                       and offer.metrics['catalog_read']['parent_category_id'] == PARENT['id']
                       for offer in offers.values())
        assert fixture.calls == [(367, 1), (477, 1)]
        cursors = {row['state']['bristol_category_id']: row for row in engine.catalog_queue.rows()}
        assert set(cursors) == {367, 477}
        selected, sibling = cursors[367], cursors[477]
        assert selected['id'] != sibling['id']
        assert selected['state']['bristol_food_menu']['fingerprint'] == sibling['state']['bristol_food_menu']['fingerprint']
        assert selected['seen_ids'] == HEAD and sibling['seen_ids'] == SIBLING_HEAD
        assert selected['unresolved_ids'] == [HIDDEN] and not sibling['unresolved_ids']
        for child, row in cursors.items():
            state = row['state']
            assert row['status'] == 'pending' and state['next_offset'] == 24
            assert state['scope'] == 'published_product_category' and state['total_index_hits'] is None
            assert state['bristol_category_title'] == CHILDREN[child]
            assert state['bristol_category_slug'] == PARENT['slug']
            assert state['bristol_category_parent_id'] == PARENT['id']
            assert state['bristol_category_parent_title'] == PARENT['name']
            assert {'id': child, 'title': CHILDREN[child], 'slug': PARENT['slug'], 'parent_id': PARENT['id'],
                    'parent_title': PARENT['name']} in state['bristol_food_menu']['categories']
    finally:
        await engine.transport.close()

    fixture.resumed = True
    fixture.calls.clear()
    reopened = Engine(tmp_path)
    try:
        result = await continue_bristol(reopened, selected)
        updated = reopened.catalog_queue.get(selected['id'])
        assert reopened.catalog_queue.get(sibling['id']) == sibling
        depths = {row['published_category']['category_id']: row for row in CatalogProgress(tmp_path).rows()}
        assert depths.keys() == {367, 477}
        assert all(row['scope'] == 'published_product_category' for row in depths.values())
        assert all(row['total'] is None and not row['complete'] and not row['full_assortment_verified']
                   for row in depths.values())
        assert depths[477]['unique_products_read'] == depths[477]['sku_price_observations']['with_saved_price_evidence'] == 24
        assert depths[477]['end_reached'] is False
        if toy_on_tail:
            assert fixture.calls == [(367, 1), (367, 2)]
            assert result['status'] == 'category_context_unverified' and result['pages_read'] == 0
            assert updated['state']['next_offset'] == 24 and updated['seen_ids'] == HEAD
            assert depths[367]['unique_products_read'] == 24 and depths[367]['end_reached'] is False
            assert depths[367]['sku_price_observations']['with_saved_price_evidence'] == 23
        else:
            assert fixture.calls == [(367, 1), (367, 2), (367, 1)]
            assert result['continuation']['pages_read'] == 1
            assert updated['status'] == 'complete' and updated['state']['next_offset'] is None
            assert updated['seen_ids'] == HEAD + TAIL and updated['unresolved_ids'] == [HIDDEN]
            assert depths[367]['unique_products_read'] == 26 and depths[367]['end_reached'] is True
            assert depths[367]['sku_price_observations']['with_saved_price_evidence'] == 25
            source, = reopened._get_snapshot(result['search_id']).results
            tail = {offer.catalog_product_id: offer for offer in source.offers if offer.catalog_product_id in TAIL}
            assert tail.keys() == set(TAIL)
            assert all(offer.price_rub == 75 and offer.observed_at == resumed_stamp and offer.stock is None
                       and offer.availability == 'unknown' and offer.nutrition.basis == 'unknown'
                       for offer in tail.values())

        with reopened.price_history.connect() as db:
            for identity in first_keys:
                assert db.execute('SELECT observed, price FROM prices WHERE identity = ?', (identity,)).fetchall() == [
                    (original_stamp, 75),
                ]
            assert db.execute('SELECT count(*) FROM prices WHERE observed = ?', (resumed_stamp,)).fetchone() == (
                0 if toy_on_tail else 2,
            )
    finally:
        await reopened.transport.close()
