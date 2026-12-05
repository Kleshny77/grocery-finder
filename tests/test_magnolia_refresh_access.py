import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from grocery.magnolia import BASE, Magnolia
from grocery.models import Offer, SearchRequest, Store
from grocery.normalize import finalize_offer
from grocery.selected_refresh import refresh


def offer(sku, *, store_id='9', channel='direct'):
    store = Store(id=store_id,name='Магнолия',address=f'Москва, Тестовая улица, {store_id}',
                  latitude=55.8,longitude=37.7)
    return finalize_offer(Offer(id=f'{store_id}:{sku}',catalog_product_id=sku,source='magnolia',
        sales_channel=channel,name=f'Творог {sku} 200 г',price_rub=99.99,store=store,
        store_context_verified=True,fulfillment='pickup',url=BASE+f'/catalog/product_{sku}/'))


def context(item):
    return '<script id="mgnl-state">'+json.dumps({
        'hasStore':True,'pickup':True,'regionId':10970,
        'store':{'id':int(item.store.id),'address':item.store.address},
    })+'</script>'


def detail(item):
    return context(item)+f'''<h1>{item.name}</h1>
      <section data-m-pdp-buy data-m-product="{item.catalog_product_id}" data-price="79.99" data-measure="шт">
        <span class="m-price__now">79,99 ₽</span>
      </section>
      <section class="m-pdp-facts__nutri"><h2>Пищевая ценность на 100 г</h2>
        <span class="m-nutri__value">120</span><span class="m-nutri__label">ккал</span>
      </section>'''


def install_client(monkeypatch, handler):
    monkeypatch.setattr(Magnolia,'client',lambda _:httpx.AsyncClient(
        base_url=BASE,transport=httpx.MockTransport(handler),follow_redirects=True))


def engine():
    return SimpleNamespace(transport=None,search_lock=asyncio.Lock())


@pytest.mark.asyncio
@pytest.mark.parametrize('stage',['selector','detail','catalog-fallback','recovered-detail'])
@pytest.mark.parametrize(('status','headers'),[
    (401,{}),(403,{}),(429,{}),(200,{'Retry-After':'60'}),(503,{'Retry-After':'60'}),
])
async def test_magnolia_access_refusal_stops_all_remaining_branches(
        monkeypatch,stage,status,headers):
    first, blocked, other = offer('100'),offer('101'),offer('102',store_id='10')
    unsupported=offer('103',channel='yandex_eda')
    calls=[]

    def denied():
        return httpx.Response(status,headers=headers,text='private-response-body')

    def handle(request):
        calls.append((request.method,request.url.path))
        if request.method=='POST':
            if stage=='selector':return denied()
            assert request.url.params['action']=='9'
            return httpx.Response(200,text="$.cookie('current_region', 10970,")
        if request.url.path=='/catalog/product_100/':return httpx.Response(200,text=detail(first))
        if request.url.path=='/catalog/product_101/':
            return denied() if stage=='detail' else httpx.Response(404)
        if request.url.path=='/catalog/':
            if stage=='catalog-fallback':return denied()
            return httpx.Response(200,text=context(blocked)+
                '<article data-m-product="101"><a class="m-card__title" href="/catalog/recovered_101/">Творог</a></article>')
        if request.url.path=='/catalog/recovered_101/' and stage=='recovered-detail':return denied()
        raise AssertionError('A request continued after Magnolia refused access')

    install_client(monkeypatch,handle)
    rows=(await refresh(engine(),[first,blocked,other,unsupported],SearchRequest(query='творог')))['items']
    expected=[('POST','/bitrix/js/ctweb.yandexdelivery.custom/regionality.php')]
    if stage!='selector':expected += [('GET','/catalog/product_100/'),('GET','/catalog/product_101/')]
    if stage in {'catalog-fallback','recovered-detail'}:expected += [('GET','/catalog/')]
    if stage=='recovered-detail':expected += [('GET','/catalog/recovered_101/')]
    assert calls==expected
    assert [row['status'] for row in rows]==[
        'network_blocked' if stage=='selector' else 'refreshed','network_blocked','network_blocked','not_supported']
    if stage!='selector':assert rows[0]['current']['price_rub']==79.99
    assert rows[1]['current'] is rows[2]['current'] is None
    assert 'private-response-body' not in json.dumps(rows)


@pytest.mark.asyncio
async def test_magnolia_access_stop_survives_refresh_chunking_and_keeps_other_channels(monkeypatch):
    items=[offer(str(100+i)) for i in range(22)]
    items.append(offer('200',channel='yandex_eda'))
    items.append(Offer(id='other',source='unrelated_test_source',name='Другой товар',price_rub=10))
    calls=[]

    def handle(request):
        calls.append((request.method,request.url.path))
        if request.method=='POST':return httpx.Response(200,text="$.cookie('current_region', 10970,")
        assert request.url.path=='/catalog/product_100/'
        return httpx.Response(403)

    install_client(monkeypatch,handle)
    batches=[]
    rows=(await refresh(engine(),items,SearchRequest(query='творог'),
                        on_batch=lambda offset,rows:batches.append((offset,len(rows)))))['items']
    assert len(calls)==2 and batches==[(0,20),(20,4)]
    assert [row['status'] for row in rows]==['network_blocked']*22+['not_supported']*2
    assert all(row['current'] is None for row in rows)


@pytest.mark.asyncio
async def test_magnolia_non_access_failure_does_not_stop_next_product(monkeypatch):
    first, second=offer('100'),offer('101')
    calls=[]

    def handle(request):
        calls.append(request.url.path)
        if request.method=='POST':return httpx.Response(200,text="$.cookie('current_region', 10970,")
        if request.url.path=='/catalog/product_100/':return httpx.Response(500)
        assert request.url.path=='/catalog/product_101/'
        return httpx.Response(200,text=detail(second))

    install_client(monkeypatch,handle)
    rows=(await refresh(engine(),[first,second],SearchRequest(query='творог')))['items']
    assert [row['status'] for row in rows]==['unconfirmed','refreshed']
    assert calls[-1]=='/catalog/product_101/'


@pytest.mark.asyncio
async def test_recovered_magnolia_nutrition_uses_current_canonical_product_url(monkeypatch):
    item=offer('100'); old=item.model_dump()

    def handle(request):
        if request.method=='POST':return httpx.Response(200,text="$.cookie('current_region', 10970,")
        if request.url.path=='/catalog/product_100/':return httpx.Response(404)
        if request.url.path=='/catalog/':
            return httpx.Response(200,text=context(item)+
                '<article data-m-product="100"><a class="m-card__title" href="/catalog/new_slug/">Творог</a></article>')
        if request.url.path=='/catalog/new_slug/':
            return httpx.Response(302,headers={'Location':'/catalog/canonical_slug/?tracking=old'})
        assert request.url.path=='/catalog/canonical_slug/'
        return httpx.Response(200,text=detail(item))

    install_client(monkeypatch,handle)
    row,=(await refresh(engine(),[item],SearchRequest(query='творог')))['items']
    assert row['status']=='refreshed'
    assert row['current']['url']==BASE+'/catalog/canonical_slug/'
    assert row['current']['nutrition']['evidence']==BASE+'/catalog/canonical_slug/'
    assert row['current']['nutrition']['kcal']==120
    assert item.model_dump()==old


@pytest.mark.asyncio
@pytest.mark.parametrize('reply',['priced','explicit_unavailable','limit_only','rate_limited','missing','fallback_failed'])
async def test_due_pickup_card_preserves_price_and_choice_independently(tmp_path,monkeypatch,reply):
    from datetime import datetime, timedelta, timezone

    from fastapi import FastAPI
    from grocery.budget import BudgetClient
    from grocery.engine import Engine
    from grocery.wishlist import due_wishlist_offers, install, key_of

    clock = datetime.now(timezone.utc)
    old_stamp = (clock-timedelta(hours=26)).isoformat()
    saved = offer('100',channel='magnolia_online_pickup').model_copy(update={'observed_at':old_stamp})
    recent = offer('200',channel='magnolia_online_pickup')
    raw = saved.model_dump()
    calls = []

    def handle(request):
        calls.append((request.method,request.url.path))
        if request.method=='POST':
            assert request.url.params['action']==saved.store.id
            return httpx.Response(200,text="$.cookie('current_region', 10970,")
        if request.url.path=='/catalog/' and reply in {'missing','fallback_failed'}:
            assert request.url.params['q'] in {saved.name,saved.catalog_product_id}
            if reply=='fallback_failed':
                return httpx.Response(500)
            return httpx.Response(200,text=context(saved))
        assert request.url.path=='/catalog/product_100/'
        if reply in {'missing','fallback_failed'}:
            return httpx.Response(404)
        if reply=='rate_limited':
            return httpx.Response(429,headers={'Retry-After':'1800'})
        if reply=='priced':
            return httpx.Response(200,text=detail(saved))
        no_quote = detail(saved).replace('<span class="m-price__now">79,99 ₽</span>','')
        attributes = 'data-max="0" class="is-out"' if reply=='explicit_unavailable' else 'data-max="4"'
        return httpx.Response(200,text=no_quote.replace('data-m-pdp-buy',f'data-m-pdp-buy {attributes}'))

    monkeypatch.setattr(Magnolia,'client',lambda _:BudgetClient(
        base_url=BASE,transport=httpx.MockTransport(handle),follow_redirects=True))
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = install(app,engine)
    wishlist = app.state.wishlist
    token = wishlist.register('magnolia-due',[raw,recent.model_dump()],'Проверка')
    wishlist.import_selection('magnolia-due',token,[key_of(raw),key_of(recent.model_dump())],1)
    headers = {'Idempotency-Key':'magnolia-due-card'}
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            first = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            done = (await client.get('/api/wishlist/jobs/'+first['job_id'])).raise_for_status().json()
            same = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            view = (await client.get('/api/wishlist')).raise_for_status().json()
            if reply=='priced':
                next_slot = (await client.post('/api/wishlist/refresh-due-prices',headers={
                    'Idempotency-Key':'magnolia-price-recent'})).raise_for_status().json()
                assert next_slot['status']=='not_due'
    finally:
        await jobs.close()
        await engine.transport.close()

    expected = [('POST','/bitrix/js/ctweb.yandexdelivery.custom/regionality.php'),('GET','/catalog/product_100/')]
    if reply=='missing':
        expected += [('GET','/catalog/')]*2
    if reply=='fallback_failed':
        expected += [('GET','/catalog/')]
    assert first['job_id']==same['job_id'] and done['request_budget']['used']==len(expected)
    assert calls==expected
    assert view['counts']['wishlist']==2
    row = next(item for item in view['items'] if item['key']==key_of(raw))
    observation = row['observation']
    assert done['check_summary']['price_read'] == int(reply=='priced')
    assert done['check_summary']['availability_read'] == int(reply=='explicit_unavailable')
    assert observation['availability_observation']['state'] == ('unavailable' if reply=='explicit_unavailable' else 'unknown')
    assert not observation['physical_stock_guaranteed']
    if reply=='priced':
        assert row['current']['price_rub']==79.99 and observation['price_observed_at']>old_stamp
    else:
        assert observation['price_observed_at']==old_stamp and not observation['price_observation_fresh']
    if reply=='rate_limited':
        assert engine.catalog_queue.source_retry_after('magnolia')>=clock.timestamp()+1800
    if reply=='missing':
        assert row['check_status']=='product_page_missing'
        due, _ = due_wishlist_offers([row],clock+timedelta(hours=2),{})
        assert not due
        due, _ = due_wishlist_offers([row],clock+timedelta(hours=25),{})
        assert len(due)==1
    if reply=='fallback_failed':
        assert row['check_status']=='unconfirmed'
        due, _ = due_wishlist_offers([row],clock+timedelta(hours=2),{})
        assert len(due)==1
