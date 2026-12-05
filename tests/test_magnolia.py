import pytest,json
import asyncio
from types import SimpleNamespace

import httpx

from grocery.models import Offer, SearchRequest, Store, now
from tests.retail_requests import retail_search_request
from grocery.magnolia import (BASE, Cards, Magnolia, native_shops, parse_card, parse_category_card_fields,
                              parse_selected_product, read_catalog_page, validate_context)
from grocery.selected_refresh import refresh
from grocery.budget import BudgetExceeded

def test_official_locator_and_retailer_selected_context():
    raw={'ID':185,'ACTIVE':'Y','ADDRESS':'Открытое шоссе, 18А к3','POINT':['55.817042','37.746260']}
    req=retail_search_request(query='творог');req.location.radius_m=3000
    s,=native_shops('"STORES":'+json.dumps([raw]),req)
    def state(id=185,pickup=True):return '<script id="mgnl-state">'+json.dumps({'hasStore':True,'store':{'id':id},'pickup':pickup})+'</script>'
    validate_context(state(),s)
    with pytest.raises(ValueError):validate_context(state(id=26),s)
    with pytest.raises(ValueError):validate_context(state(pickup=False),s)
    parser=Cards();parser.feed('<article data-m-product="1" data-price="99.9" data-measure="шт"><a class="m-card__title" href="/catalog/tvorog/">Творог 200г</a></article><link rel="next" href="/catalog/?q=x&amp;PAGEN_2=2">')
    offer=parse_card(parser.cards[0],s,now())
    assert offer.price_rub==99.9 and offer.unit_price==499.5 and offer.stock is None
    assert parser.next.endswith('PAGEN_2=2')


def test_pickup_card_revalidates_branch_product_and_ignores_recommendation_price():
    selected = Store(id='9', name='Магнолия', address='9-я Парковая, 30 стр. 1')
    old = Offer(id='9:76183', catalog_product_id='76183', source='magnolia',
                sales_channel='magnolia_online_pickup', name='Шоколад 93 г', price_rub=99.99,
                store=selected)
    page = '''
    <script id="mgnl-state">{"hasStore":true,"pickup":true,"store":{"id":9}}</script>
    <h1>Шоколад 93 г</h1>
    <section data-m-pdp-buy data-m-product="76183" data-price="99.99" data-measure="шт" data-max="0" class="is-out">
      <span class="m-price__now">99,99 ₽</span>
      <span class="m-price__old"><span>Было</span> 499,99 ₽</span>
    </section>
    <section><span class="m-price__old">599,99 ₽</span></section>
    '''
    fresh = parse_selected_product(page, old, now())
    assert fresh.price_rub == 99.99 and fresh.regular_price_rub == 499.99
    assert fresh.availability == 'unavailable' and fresh.stock is None
    assert fresh.id == old.id and fresh.sales_channel == old.sales_channel
    assert fresh.stock_observed_at == fresh.observed_at
    assert fresh.stock_evidence == 'magnolia_pickup_card_unavailable'
    previous = old.model_copy(update={'stock': 3, 'stock_observed_at': '2026-01-01T10:00:00+00:00',
        'stock_evidence': 'older_catalog', 'price_valid_until': '2026-01-01T10:00:00+00:00',
        'single_price_rub': 42, 'single_requires_loyalty': True, 'price_condition': 'previous promotion'})
    current = parse_selected_product(page.replace('data-max="0" class="is-out"', 'data-max="5"'), previous, now())
    assert current.availability == 'unknown'
    assert current.stock is None and current.stock_observed_at is None and current.stock_evidence is None
    assert current.price_valid_until is None and current.price_condition is None
    assert current.single_price_rub is None and current.single_requires_loyalty is None
    assert parse_selected_product(page.replace('data-m-product="76183"', 'data-m-product="1"'), old, now()) is None
    with pytest.raises(ValueError):
        parse_selected_product(page.replace('"id":9', '"id":128'), old, now())
    with pytest.raises(ValueError):
        parse_selected_product(page.replace('"hasStore":true', '"hasStore":true,"regionId":100'),
                               old, now(), region='99')


def test_native_magnolia_photo_and_nutrition_are_bound_to_product_and_label_basis():
    store = Store(id='9',name='Магнолия')
    old = Offer(id='9:164638',catalog_product_id='164638',source='magnolia',name='Пирожное А1 47 г',
                price_rub=49.99,store=store)
    page = """
    <script id="mgnl-state">{"hasStore":true,"pickup":true,"store":{"id":9}}</script>
    <h1>Пирожное А1 47 г</h1>
    <img class="m-pgal__img" src="/upload/iblock/test.webp" alt="Пирожное А1 47 г">
    <img class="m-pgal__img" src="/upload/iblock/other.webp" alt="Другой товар">
    <section data-m-pdp-buy data-m-product="164638" data-price="49.99" data-measure="шт">
      <span class="m-price__now">49,99 ₽</span>
    </section>
    <section class="m-pdp-facts__nutri"><h2>Пищевая ценность на 100&nbsp;г</h2>
      <span class="m-nutri__value">340,8</span><span class="m-nutri__label">ккал</span>
      <span class="m-nutri__value">8,6<span class="m-pdp-nutri__unit">&nbsp;г</span></span><span class="m-nutri__label">белки</span>
    </section>
    """
    result = parse_selected_product(page,old,now())
    assert result.nutrition.basis=='100g'
    assert result.nutrition.kcal==340.8 and result.nutrition.protein==8.6
    assert result.nutrition.fiber is None
    assert result.metrics['product_photo']['images']==[BASE+'/upload/iblock/test.webp']
    assert parse_selected_product(page.replace('на 100&nbsp;г','на порцию'),old,now()).nutrition.basis=='unknown'

    ranged = parse_selected_product(page.replace('340,8', '60–67'), old, now())
    assert ranged.nutrition.basis == '100g'
    assert ranged.nutrition.kcal is None and ranged.nutrition.ranges == {'kcal': [60, 67]}
    assert ranged.nutrition.fat is None
    wrong_unit = parse_selected_product(page.replace('340,8', '60 кДж'), old, now())
    assert wrong_unit.nutrition.kcal is None
    for implausible in ('2 180', '2180'):
        inconsistent = parse_selected_product(page.replace('340,8', implausible), old, now())
        assert inconsistent.nutrition.kcal is None and inconsistent.nutrition.protein == 8.6


@pytest.fixture
def magnolia_unpriced_card():
    store = Store(id='9', name='Магнолия', address='Москва, Тестовая улица, 9', latitude=55.8, longitude=37.7)
    anchor = {'sku': '11249', 'name': 'молоко  900 мл', 'path': '/catalog/milk/', 'measure': 'шт'}
    page = '''
    <script id="mgnl-state">{"hasStore":true,"pickup":true,"store":{"id":9},"regionId":99}</script>
    <h1>Молоко 900 мл</h1>
    <img class="m-pgal__img" src="/upload/iblock/test/milk.webp" alt="Молоко 900 мл">
    <img class="m-pgal__img" src="/upload/iblock/test/milk.webp" alt="Молоко 900 мл">
    <img class="m-pgal__img" src="https://other.example/upload/iblock/milk.webp" alt="Молоко 900 мл">
    <img class="m-pgal__img" src="/upload/iblock/test/other.webp" alt="Молоко 2 л">
    <section data-m-pdp-buy data-m-product="11249" data-measure="шт" data-max="0" class="is-out"></section>
    <section class="m-pdp-facts__nutri"><h2>Пищевая ценность на 100&nbsp;мл</h2>
      <span class="m-nutri__value">52</span><span class="m-nutri__label">ккал</span>
      <span class="m-nutri__value">3,2</span><span class="m-nutri__label">белки</span>
      <span class="m-nutri__value">0</span><span class="m-nutri__label">жиры</span>
      <span class="m-nutri__value">4,8</span><span class="m-nutri__label">углеводы</span>
    </section>
    '''
    return store, anchor, page


def test_magnolia_category_card_records_exact_fields_without_price(magnolia_unpriced_card):
    store, anchor, page = magnolia_unpriced_card
    stamp = now()
    fields = parse_category_card_fields(page, store, '99', anchor, stamp)
    assert fields['exact_name'] == 'Молоко 900 мл' and fields['observed_at'] == stamp
    assert fields['published_availability'] == 'out_of_stock'
    assert fields['photo_urls'] == [BASE + '/upload/iblock/test/milk.webp']
    nutrition = fields['nutrition']
    assert nutrition['basis'] == '100ml' and nutrition['evidence'] == BASE + anchor['path']
    assert [nutrition[key] for key in ('kcal', 'protein', 'fat', 'carbs')] == [52, 3.2, 0, 4.8]
    assert 'price_rub' not in fields

    available = page.replace('data-max="0" class="is-out"', 'data-max="3"')
    assert parse_category_card_fields(available, store, '99', anchor, stamp)['published_availability'] == 'unknown'
    with pytest.raises(ValueError, match='Wrong selected branch or mode'):
        parse_category_card_fields(page.replace('"id":9', '"id":21'), store, '99', anchor, stamp)


@pytest.mark.parametrize(('old', 'new'), [
    ('data-m-product="11249"', 'data-m-product="11250"'),
    ('<h1>Молоко 900 мл</h1>', '<h1>Молоко 930 мл</h1>'),
    ('data-measure="шт"', 'data-measure="кг"'),
    ('<h1>Молоко 900 мл</h1>', '<h1>Молоко 900 мл</h1><h1>Другая карточка</h1>'),
])
def test_magnolia_category_card_rejects_mismatched_variant(magnolia_unpriced_card, old, new):
    store, anchor, page = magnolia_unpriced_card
    assert parse_category_card_fields(page.replace(old, new), store, '99', anchor, now()) is None


@pytest.mark.asyncio
async def test_magnolia_category_cursor_retains_exact_listing_photos_for_unpriced_sku(magnolia_unpriced_card):
    store, _, _ = magnolia_unpriced_card
    category = {'path': '/catalog/moloko/', 'title': 'Молоко'}
    image_paths = [f'/upload/iblock/test/milk_{index}.webp' for index in range(4)]
    images = ''.join(f'<img class="m-card__img" alt="Молоко 900 мл" src="{path}">' for path in image_paths)
    text = f'''
    <script id="mgnl-state">{{"hasStore":true,"pickup":true,"store":{{"id":9}},"regionId":99}}</script>
    <div class="m-page-head"><h1>Молоко</h1><span class="m-page-head__count">1 товар</span></div>
    <article data-m-product="11249" data-measure="шт">
      <img class="m-card__img" alt="Молоко 2 л" src="/upload/iblock/test/other.webp">
      <img class="m-card__img" alt="Молоко 900 мл" src="https://other.example/upload/iblock/milk.webp">
      {images}<a class="m-card__title" href="/catalog/milk/">Молоко 900 мл</a>
    </article>
    '''
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=text))) as client:
        page = await read_catalog_page(client, store, 'категория Молоко', '99', 1,
                                       BASE + category['path'], category=category)
    assert not page.stop and page.prices == []
    cursor = page.cursor(store, 'категория Молоко', '99', category=category)
    assert cursor['unresolved_product_ids'] == ['11249']
    assert cursor['magnolia_category_photo_urls'] == {'11249': [BASE + path for path in image_paths[:3]]}


def test_catalog_keeps_only_the_thumbnail_of_the_exact_magnolia_package():
    store = Store(id='185', name='Магнолия')
    parser = Cards()
    suffix = '/upload/resize_cache/iblock/test/400_400_1/milk.webp'
    parser.feed(f'''
      <article data-m-product="11249" data-price="95.99" data-measure="шт">
        <img class="m-card__img" alt="Молоко 900 мл" src="{suffix}">
        <img class="m-card__img" alt="Молоко 900 мл" src="https://[broken/image.webp">
        <img class="m-card__img" alt="Молоко 900 мл" src="https://other.example{suffix}">
        <img class="m-card__img" alt="Молоко 2 л" src="/upload/iblock/test/different.webp">
        <a class="m-card__title" href="/catalog/milk/">Молоко 900 мл</a>
      </article>
    ''')
    offer = parse_card(parser.cards[0], store, now())
    assert offer.amount == 900 and offer.amount_unit == 'ml'
    assert offer.metrics['product_photo']['images'] == [BASE + suffix]


@pytest.mark.asyncio
@pytest.mark.parametrize('next_query,pages,stop_reason', [('молоко',2,'repeated_page'), ('сыр',1,'pagination_context_changed')])
async def test_search_keeps_verified_magnolia_page_when_later_window_is_invalid(monkeypatch, next_query, pages, stop_reason):
    store = dict(ID=9, ACTIVE='Y', ADDRESS='Тестовая, 9', POINT=[55.8,37.7])
    context = '<script id="mgnl-state">{"hasStore":true,"pickup":true,"regionId":0,"store":{"id":9}}</script>'
    card = ('<article data-m-product="1" data-price="91" data-measure="шт">'
            '<a class="m-card__title" href="/catalog/milk/">Молоко 900 г</a></article>')
    requests = []

    def handle(request):
        if request.url.path.endswith('delivery.php'):
            return httpx.Response(200, text='"STORES":'+json.dumps([store]))
        if request.url.path.endswith('regionality.php'):
            return httpx.Response(200, text="$.cookie('current_region', 99,")
        requests.append(request.url.params.get('PAGEN_2', '1'))
        return httpx.Response(200, text=context+card+
            f'<link rel="next" href="/catalog/?q={next_query}&amp;PAGEN_2=2">')

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(handle)))
    req = SearchRequest(query='молоко', location={'latitude':55.8,'longitude':37.7,'radius_m':100})
    result = await Magnolia(None).search(req)
    assert [offer.catalog_product_id for offer in result.offers] == ['1']
    branch, = result.browser_evidence['branches']
    assert len(requests) == branch['pages_read'] == pages
    assert branch['stop_reason'] == stop_reason and result.truncated
    assert branch['unique_skus_returned'] == 1 and branch['duplicate_sku_rows'] == pages - 1
    assert branch['selector_region_id'] == '99' and not branch['region_confirmed_on_pages']


@pytest.mark.asyncio
@pytest.mark.parametrize('listing_sku,page_title,expected', [
    ('99999','Пирожное А1 62 г','product_page_missing'),
    ('164637','Пирожное А1 62 г','refreshed'),
    ('164637','Пирожное А1 62 г с персиком','identity_changed'),
    ('164637_by_sku','Пирожное А1 62 г','refreshed'),
])
async def test_saved_magnolia_404_recovers_only_the_same_package(monkeypatch,listing_sku,page_title,expected):
    store = Store(id='9', name='Магнолия', address='9-я Парковая, 30 стр. 1',latitude=55.8,longitude=37.7)
    old = Offer(id='9:164637', catalog_product_id='164637', source='magnolia',
                sales_channel='magnolia_online_pickup', name='Пирожное А1 62 г',
                price_rub=49.99, amount=62, amount_unit='g', store=store, store_context_verified=True,
                url=BASE+'/catalog/pirozhnoe_a1/')
    context='<script id="mgnl-state">{"hasStore":true,"pickup":true,"store":{"id":9}}</script>'

    def request(req):
        if req.method == 'POST':
            assert req.url.params['action'] == store.id
            return httpx.Response(200, text="$.cookie('current_region', 10970,")
        if req.url.path == '/catalog/pirozhnoe_a1/':
            return httpx.Response(404)
        if req.url.path == '/catalog/':
            query=req.url.params['q']
            assert query in {old.name,old.catalog_product_id}
            actual_sku=listing_sku if listing_sku!='164637_by_sku' else (
                '164637' if query==old.catalog_product_id else '99999')
            return httpx.Response(200,text=context+f'<article data-m-product="{actual_sku}">'
                                  '<a class="m-card__title" href="/catalog/new_slug/">Пирожное А1</a></article>')
        assert req.url.path == '/catalog/new_slug/'
        return httpx.Response(200,text=context+f'<h1>{page_title}</h1>'
                              '<section data-m-pdp-buy data-m-product="164637" data-price="39.99" data-measure="шт">'
                              '<span class="m-price__now">39,99 ₽</span></section>')

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(request),
    ))
    engine = SimpleNamespace(transport=None, search_lock=asyncio.Lock())
    item, = (await refresh(engine, [old], SearchRequest(query='Пирожное')))['items']
    assert item['status']==expected
    if expected=='refreshed':
        assert item['current']['url']==BASE+'/catalog/new_slug/'
        assert item['current']['price_rub']==39.99 and item['observation']['price_fresh']
    else:
        assert item['current'] is None and item['observation']['state']=='unread'


PICKUP_TEST_STORE = dict(ID=9, ACTIVE='Y', ADDRESS='Москва, Тестовая улица, 9', POINT=[55.8,37.7])
PICKUP_REQUEST = {'query':'молоко','sources':['magnolia'],'per_source_limit':10,
                  'location':{'latitude':55.8,'longitude':37.7,'radius_m':100}}
LAST_PAGE = (
    '<nav class="m-pager" aria-label="Страницы каталога">'
    '<span class="m-pager__item is-disabled" aria-hidden="true">'
    '<svg><use href="/icons.svg#chevron-right"/></svg></span></nav>'
)


def pickup_page(ids, *, store=9, region=0, navigation=LAST_PAGE):
    state = json.dumps({'hasStore':True,'store':{'id':store},'pickup':True,'regionId':region})
    cards = ''.join(f'<article data-m-product="{sku}" data-price="91" data-measure="шт">'
                    '<a class="m-card__title" href="/catalog/milk/">Молоко 900 г</a></article>' for sku in ids)
    return f'<script id="mgnl-state">{state}</script>{cards}{navigation}'


@pytest.mark.asyncio
async def test_magnolia_preserves_validated_boundaries_and_prices_when_budget_runs_out(monkeypatch):
    def handle(request):
        if request.url.path.endswith('delivery.php'):
            return httpx.Response(200, text='"STORES":'+json.dumps([PICKUP_TEST_STORE]))
        if request.url.path.endswith('regionality.php'):
            return httpx.Response(200, text="$.cookie('current_region', 99,")
        if request.url.params.get('PAGEN_2') == '2':
            raise BudgetExceeded
        return httpx.Response(200, text=pickup_page([1, 2],
            navigation='<link rel="next" href="/catalog/?q=молоко&amp;PAGEN_2=2">'))

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(base_url=BASE,transport=httpx.MockTransport(handle)))
    result = await Magnolia(None).search(SearchRequest.model_validate(PICKUP_REQUEST))
    branch, = result.browser_evidence['branches']
    cursor, = result.browser_evidence['pagination']
    assert branch['stop_reason'] == 'request_budget' and branch['verified_pages'] == 1
    assert cursor['page'] == 1 and cursor['next_page'] == 2 and 'stop_reason' not in cursor
    assert {offer.catalog_product_id for offer in result.offers} == {'1','2'}


@pytest.mark.asyncio
@pytest.mark.parametrize('fault,expected_status', [
    (None,None), ('changed_boundary','index_restarted'), ('overlap','overlapping_pages'),
    ('wrong_branch','context_unverified'), ('conflicting_region','context_unverified'),
    ('malformed_state','context_unverified'),
    ('pager_changed','pagination_context_changed'), ('query_filter_added','pagination_context_changed'),
    ('next_missing','pagination_unverified'), ('redirect','page_unavailable'),
])
async def test_magnolia_continues_saved_api_queue_in_a_new_engine(tmp_path, monkeypatch, fault, expected_status):
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    accesses = []
    selections = []
    verified_next = '<link rel="next" href="/catalog/?q=молоко&amp;PAGEN_2=2">'

    def handle(request):
        assert request.url.host == 'shop.mgnl.ru'
        if request.url.path.endswith('delivery.php'):
            return httpx.Response(200, text='"STORES":'+json.dumps([PICKUP_TEST_STORE]))
        if request.url.path.endswith('regionality.php'):
            selections.append(request.url.params['action'])
            return httpx.Response(200, text="$.cookie('current_region', 99,")
        number = int(request.url.params.get('PAGEN_2','1'))
        accesses.append(number)
        if number == 1:
            ids = list(range(1,11))
            if fault == 'changed_boundary' and accesses.count(1) == 2:
                ids.reverse()
            return httpx.Response(200,text=pickup_page(ids,navigation=verified_next))
        if fault == 'redirect':
            return httpx.Response(302,headers={'Location':'https://example.net/'})
        if fault == 'malformed_state':
            return httpx.Response(200,text='<script id="mgnl-state">[]</script>')
        navigation = LAST_PAGE
        if fault == 'pager_changed':
            navigation = '<link rel="next" href="/catalog/?q=молоко&amp;PAGEN_1=3">'
        elif fault == 'query_filter_added':
            navigation = '<link rel="next" href="/catalog/?q=молоко&amp;PAGEN_2=3&amp;sort=price">'
        elif fault == 'next_missing':
            navigation = ''
        return httpx.Response(200,text=pickup_page([10,12] if fault=='overlap' else [11,12],
            store=21 if fault=='wrong_branch' else 9, region=100 if fault=='conflicting_region' else 0,
            navigation=navigation))

    monkeypatch.setattr(Magnolia, 'client', lambda _: httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(handle), follow_redirects=True))
    original = Engine(tmp_path)
    try:
        initial = await original.search(SearchRequest.model_validate(PICKUP_REQUEST))
        assert initial['search_id'] and original.catalog_queue.rows()[0]['state']['next_page'] == 2
    finally:
        await original.transport.close()
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as api:
            row, = (await api.get('/api/catalog-queue')).json()['cursors']
            continuation = (await api.post('/api/catalog-queue/continue',json={'queue_id':row['id']})).json()
            while continuation.get('status') == 'running':
                continuation = (await api.get(f"/api/catalog-queue/jobs/{continuation['job_id']}")).json()
            progress = (await api.get('/api/catalog-progress')).json()
        cursor, = engine.catalog_queue.rows()
        catalog_pass, = progress['passes']
        assert not cursor['full_assortment_verified'] and not catalog_pass['complete']
        assert catalog_pass['scope']=='search_results' and catalog_pass['total'] is None
        assert selections == ['9','9']
        assert accesses == ([1,1] if fault=='changed_boundary' else [1,1,2])
        if expected_status:
            assert continuation['status'] == expected_status
            assert not catalog_pass['end_reached'] and catalog_pass['unique_products_read'] == 10
            if expected_status == 'index_restarted':
                assert cursor['state']['next_page'] == 1 and not cursor['seen_ids']
            else:
                assert cursor['state']['next_page'] == 2 and cursor['last_error'] == expected_status
        else:
            assert continuation['continuation']['pages_read'] == 1
            assert cursor['status']=='complete' and catalog_pass['end_reached']
            assert catalog_pass['unique_products_read']==12
            offers = engine._get_snapshot(continuation['search_id']).results[0].offers
            assert {offer.catalog_product_id for offer in offers} == {'11','12'}
            assert all(o.store.id=='9' and o.stock is None for o in offers)
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()
