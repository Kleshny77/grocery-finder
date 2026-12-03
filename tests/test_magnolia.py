import pytest,json
import asyncio
from types import SimpleNamespace

import httpx

from grocery.models import Offer, SearchRequest, Store, now
from grocery.magnolia import BASE,Magnolia,native_shops,validate_context,Cards,parse_card,parse_selected_product
from grocery.selected_refresh import refresh

def test_official_locator_and_retailer_selected_context():
    raw={'ID':185,'ACTIVE':'Y','ADDRESS':'Открытое шоссе, 18А к3','POINT':['55.817042','37.746260']}
    req=SearchRequest(query='творог');req.location.radius_m=3000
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
    assert parse_selected_product(page.replace('data-m-product="76183"', 'data-m-product="1"'), old, now()) is None
    with pytest.raises(ValueError):
        parse_selected_product(page.replace('"id":9', '"id":128'), old, now())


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
