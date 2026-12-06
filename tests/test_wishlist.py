import json
import pytest
from grocery.wishlist import Wishlist,key_of


@pytest.mark.asyncio
@pytest.mark.parametrize(('case','outcome','price_read','stock_read'),[
    ('price','refreshed',1,1),('stock_only','availability_only',0,1),('rate_limit','network_blocked',0,0),
])
async def test_due_price_refresh_uses_one_addressed_magnit_card(tmp_path,monkeypatch,case,outcome,price_read,stock_read):
    from datetime import datetime, timedelta, timezone

    import httpx
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.models import Offer, Store
    from grocery.wishlist import install

    clock = datetime.now(timezone.utc)
    store = Store(id='56123',name='Магнит',address='Москва, Тестовая улица, 9',latitude=55.8,longitude=37.75)
    sku = '1010'
    base = 'https://magnit.ru/webgate/v2/goods/1010/stores/56123'
    old = Offer(source='magnit',id=sku,name='Сыр контрольный 200 г',store=store,store_context_verified=True,
                sales_channel='magnit_in_store',fulfillment='pickup',amount=200,amount_unit='g',
                price_rub=90,regular_price_rub=120,observed_at=(clock-timedelta(hours=2)).isoformat(),
                price_valid_until=(clock-timedelta(minutes=1)).isoformat(),
                evidence_urls=[base+'?storetype=1&catalogtype=1']).model_dump()
    fresh = {**old, 'observed_at':clock.isoformat(),'price_valid_until':None,'stock':9,
             'stock_observed_at':clock.isoformat(),'stock_evidence':'magnit_branch_detail'}
    calls = []

    async def exact(url,*,params):
        calls.append(url)
        assert url==base and params=={'storetype':'1','catalogtype':'1'}
        if case=='rate_limit':
            httpx.Response(429,request=httpx.Request('GET',url),headers={'Retry-After':'1800'}).raise_for_status()
        return {'storeCode':store.id,'id':sku,'name':old['name'],'quantity':4,
                'price':10900 if case=='price' else None}

    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = install(app,engine)
    state = app.state.wishlist
    key = key_of(old)
    token = state.register('from-a-single-card',[fresh],'Проверка')
    state.import_selection('from-a-single-card',token,[key],1)
    monkeypatch.setattr(engine.transport,'json',exact)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as client:
            path = '/api/wishlist/refresh-due-prices'
            headers = {'Idempotency-Key':'magnit-single-wishlist-pilot'}
            assert (await client.post(path,headers=headers)).raise_for_status().json()['status']=='not_due'
            # A new report with the saved, expired terms represents the next queue candidate.
            state.set_choice(key,'archive',state.selected()[0]['version'],'not_today')
            other_sku = '1011'
            old.update(id=other_sku,evidence_urls=[base.replace(sku,other_sku)+'?storetype=1&catalogtype=1'])
            token = state.register('expired-price',[old],'Проверка')
            key = key_of(old)
            state.import_selection('expired-price',token,[key],2)
            sku, base = other_sku, base.replace(sku,other_sku)
            started = (await client.post(path,headers=headers)).raise_for_status().json()
            reply = (await client.get('/api/wishlist/jobs/'+started['job_id'])).raise_for_status().json()
            repeated = (await client.post(path,headers=headers)).raise_for_status().json()
            assert repeated['job_id']==started['job_id'] and len(calls)==1
            assert reply['check_summary']['outcomes']=={key:outcome}
            assert reply['check_summary']['price_read']==price_read
            assert reply['check_summary']['availability_read']==stock_read
            current = (await client.get('/api/wishlist')).raise_for_status().json()
            row = next(item for item in current['items'] if item['key']==key)
            assert row['disposition']=='wishlist' and row['original']['observed_at']==old['observed_at']
            assert row['observation']['price_fresh'] is bool(price_read)
            assert (row['current'] or row['original'])['price_rub']==(109 if price_read else 90)
            if stock_read:
                stock = row['observation']['availability_observation']
                assert stock['state']=='available' and stock['observed_at']!=old['observed_at']
            if case=='rate_limit':
                blocked = (await client.post(path,headers={'Idempotency-Key':'magnit-next-wishlist-pilot'})).raise_for_status().json()
                assert blocked['status']=='backoff' and blocked['retry_after']>=clock.timestamp()+1800
    finally:
        await jobs.close()
        await engine.transport.close()



@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'outcome', 'price_read', 'stock_read'), [
    ('price_and_stock', 'refreshed', 1, 1), ('no_sale_limits', 'refreshed', 1, 0),
    ('stock_only', 'availability_only', 0, 1), ('pickup_sold_out', 'availability_only', 0, 1),
    ('malformed_price', 'availability_only', 0, 1), ('bad_price_object', 'availability_only', 0, 1),
    ('malformed_stock', 'refreshed', 1, 0),
    ('malformed_terms', 'unconfirmed', 0, 0), ('redirect', 'error', 0, 0),
    ('other_store', 'context_changed', 0, 0), ('other_sku', 'context_changed', 0, 0),
    ('other_variant', 'identity_changed', 0, 0), ('missing', 'product_page_missing', 0, 0),
    ('rate_limit', 'network_blocked', 0, 0),
])
async def test_due_price_refresh_uses_one_exact_lenta_pickup_card(
    tmp_path, monkeypatch, case, outcome, price_read, stock_read,
):
    from datetime import datetime, timedelta, timezone
    from urllib.parse import urlencode

    import httpx
    from fastapi import FastAPI
    from grocery.background_maintenance import save_status
    from grocery.engine import Engine
    from grocery.lenta import EXACT_ITEM_CONTEXT, EXACT_PICKUP_STOCK, exact_item_request
    from grocery.models import Offer, Store
    from grocery.publisher_backoff import publisher_retry_after
    from grocery.wishlist import install

    clock = datetime.now(timezone.utc)
    store = Store(id='382', name='Лента', address='Москва, Тестовая улица, 9', latitude=55.8, longitude=37.75)
    old = Offer(source='lenta', id='743159', catalog_product_id='743159', name='Макароны рожки 450 г',
                store=store, store_context_verified=True, sales_channel='lenta_online_pickup',
                fulfillment='pickup', amount=450, amount_unit='g', price_rub=90, regular_price_rub=130,
                observed_at=(clock-timedelta(days=2)).isoformat(), price_context_method=EXACT_ITEM_CONTEXT)
    url, params = exact_item_request(old)
    old.evidence_urls = [url+'?'+urlencode(params)]
    calls = []

    async def exact(request_url, *, params, follow_redirects):
        calls.append(request_url)
        assert not follow_redirects
        assert request_url == url and params == {'stores':'382', 'channel':'locc', 'retailBrand':'lo'}
        if case in {'rate_limit', 'missing', 'redirect'}:
            status = {'rate_limit':429, 'missing':404, 'redirect':307}[case]
            headers = {'rate_limit':{'Retry-After':'3600'}, 'redirect':{'Location':'https://example.test'}}.get(case, {})
            httpx.Response(status, request=httpx.Request('GET', url), headers=headers).raise_for_status()
        raw = {'id':old.id, 'storeId':store.id, 'name':old.name, 'count':5,
               'prices':{'price':10900,'priceRegular':13000},
               'saleLimit':{'minSaleQuantity':1,'maxSaleQuantity':5}}
        if case == 'no_sale_limits':
            raw.pop('saleLimit')
        if case == 'malformed_price':
            raw['prices']['price'] = [10900]
        if case == 'bad_price_object':
            raw['prices'] = []
        if case == 'malformed_stock':
            raw['count'] = {'old':5}
        if case == 'malformed_terms':
            raw['saleLimit']['minSaleQuantity'] = 'Минимум 1'
            raw['saleLimit']['maxSaleQuantity'] = [5]
        if case in {'stock_only', 'pickup_sold_out'}:
            raw.pop('prices')
        if case == 'pickup_sold_out':
            raw.update(count=0, saleLimit={'maxSaleQuantity':0})
        if case == 'other_store':
            raw['storeId'] = '383'
        if case == 'other_sku':
            raw['id'] = '743160'
        if case == 'other_variant':
            raw['name'] = 'Макароны спиральки 450 г'
        return raw

    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = install(app, engine)
    state = app.state.wishlist
    key = key_of(old.model_dump())
    token = state.register('lenta-pickup', [old.model_dump()], 'Проверка')
    state.import_selection('lenta-pickup', token, [key], 1)
    before = state.selected()[0]
    save_status(tmp_path, {'source_paused_until':{'magnit':clock.timestamp()+1800}})
    monkeypatch.setattr(engine.transport, 'json', exact)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
            path = '/api/wishlist/refresh-due-prices'
            headers = {'Idempotency-Key':'lenta-exact-card-test'}
            started = (await client.post(path, headers=headers)).raise_for_status().json()
            reply = (await client.get('/api/wishlist/jobs/'+started['job_id'])).raise_for_status().json()
            repeated = (await client.post(path, headers=headers)).raise_for_status().json()
            assert repeated['job_id'] == started['job_id'] and calls == [url]
            summary = reply['check_summary']
            assert summary['outcomes'] == {key:outcome}
            assert (summary['price_read'], summary['availability_read']) == (price_read, stock_read)
            row, = (await client.get('/api/wishlist')).raise_for_status().json()['items']
            assert (row['disposition'], row['selection_revision']) == ('wishlist', before['selection_revision'])
            price = row['current'] or row['original']
            assert price['price_rub'] == (109 if price_read else 90)
            assert (price['observed_at'] != old.observed_at) is bool(price_read)
            stock = row['observation']['availability_observation']
            if stock_read:
                assert stock['evidence'] == EXACT_PICKUP_STOCK and stock['observed_at'] != old.observed_at
                assert stock['state'] == ('unavailable' if case == 'pickup_sold_out' else 'available')
            else:
                assert stock['state'] == 'unknown'
            if case == 'rate_limit':
                assert publisher_retry_after(tmp_path, 'lenta') >= clock.timestamp()+3600
                assert publisher_retry_after(tmp_path, 'magnit') == 0
                blocked = (await client.post(path)).raise_for_status().json()
                assert blocked['status'] == 'backoff' and calls == [url]
    finally:
        await jobs.close()
        await engine.transport.close()


def offers():
 return [{'source':'magnit','id':str(i),'store':{'id':'774862'},'sales_channel':'magnit_in_store','name':'Товар','price_rub':100} for i in (11,12)]


def test_monitor_keeps_reviewed_identity_and_only_returns_active_rows(tmp_path):
    from grocery.models import Offer
    from grocery.product_identity import product_keys

    state = Wishlist(tmp_path)
    rows = [Offer(source='magnit',id=str(i),name=f'Творог {i} 200 г',price_rub=90).model_dump()
            for i in range(3)]
    token = state.register('review',rows[:2],'Подборка')
    state.import_selection('review', token,[key_of(rows[0])],1)
    state.register('unreviewed',rows[2:],'Непроверенное')
    monitored = state.monitor_view()
    assert [r['key'] for r in monitored['items']] == [key_of(rows[0])]
    assert set(monitored['reviewed_keys']) == {key for row in rows[:2] for key in product_keys(row)}


def test_import_is_durable_and_preserves_price_checks(tmp_path):
 s=Wishlist(tmp_path);rows=offers();token=s.register('report',rows,'Подборка')
 k=key_of(rows[0]);s.import_selection('report',token,[k],1)
 s.update_check(k,{**rows[0],'price_rub':80},'refreshed','2026-11-16T00:00:00Z')
 assert s.register('report',rows,'Подборка')==token
 s.import_selection('report',token,[k],2)
 current=Wishlist(tmp_path).view()
 assert current['counts']=={'wishlist':1,'archive':1,'pending':0}
 row=next(r for r in current['items'] if r['key']==k)
 assert row['original']['price_rub']==100 and row['current']['price_rub']==80
 assert row['change_rub']==-20
 assert s.import_selection('report',token,[],1)['status']=='superseded'
 assert s.view()['counts']['wishlist']==1


def test_wrong_token_or_unknown_ids_cannot_replace_selection(tmp_path):
 import pytest
 s=Wishlist(tmp_path);rows=offers();token=s.register('report',rows,'Подборка');k=key_of(rows[0])
 s.import_selection('report',token,[k],1)
 for auth,selected in [('wrong',[]),(token,['unknown'])]:
  with pytest.raises(ValueError):s.import_selection('report',auth,selected,2)
 assert s.view()['counts']['wishlist']==1
 assert not s.valid_token('other',token)


def test_next_report_does_not_overwrite_previous_wishes_or_archive(tmp_path):
 s=Wishlist(tmp_path);old=offers();first=s.register('first',old,'Первая')
 s.import_selection('first',first,[key_of(old[0])],1)
 new=[{**old[0],'id':'new'}];second=s.register('second',new,'Вторая')
 assert s.view()['counts']=={'wishlist':1,'archive':1,'pending':1}
 s.import_selection('second',second,[key_of(new[0])],2)
 assert s.view()['counts']=={'wishlist':2,'archive':1,'pending':0}
 s.import_selection('second',second,[],3)
 old_rows={r['key']:r['disposition'] for r in s.view()['items']}
 assert old_rows[key_of(old[0])]=='wishlist'
 assert old_rows[key_of(old[1])]=='archive'


def test_failed_check_retains_price_timestamp_without_claiming_it_current(tmp_path):
 s=Wishlist(tmp_path);rows=offers();token=s.register('report',rows,'Подборка')
 k=key_of(rows[0]);s.import_selection('report',token,[k],1)
 current={**rows[0],'price_rub':80,'observed_at':'2026-11-16T07:00:00Z'}
 s.update_check(k,current,'refreshed','2026-11-16T07:00:01Z')
 s.update_check(k,None,'unconfirmed','2026-11-17T07:00:00Z')
 row=next(r for r in s.view()['items'] if r['key']==k)
 assert row['disposition']=='wishlist' and row['check_status']=='unconfirmed'
 assert row['current']['observed_at']=='2026-11-16T07:00:00Z'
 assert row['checked_at']=='2026-11-17T07:00:00Z'


def test_large_report_materializes_only_explicit_choices(tmp_path):
    import pytest
    state = Wishlist(tmp_path)
    first, second = offers()
    key = key_of(first)
    state.register('walk', [first, second], 'Прогулка', defer_choices=True)
    assert state.report_choices('walk') == {}
    assert state.view()['items'] == []
    with pytest.raises(ValueError):
        state.set_choice(key, 'wishlist', 0, report_id='another')
    state.set_choice(key, 'wishlist', 0, report_id='walk')
    assert state.report_choices('walk')[key] == {'disposition':'wishlist', 'version':1}
    with pytest.raises(ValueError):
        state.set_choice(key, 'archive', 0, report_id='walk')
    state.set_choice(key, 'archive', 1, report_id='walk')
    assert len(state.view()['items']) == 1


def test_changed_sale_clears_only_confirmed_matching_choice(tmp_path):
 from grocery.models import now
 from grocery.deal_watch import Ledger
 s=Wishlist(tmp_path)
 offer={**offers()[0],'price_rub':61.99,'regular_price_rub':154.99,
        'observed_at':now(),'store_context_verified':True}
 key=key_of(offer);s.register('discount',[offer],'Скидки')
 chosen=s.set_choice(key,'wishlist',0,report_id='discount')
 changed={**offer,'price_rub':92.99}
 for current,status in [(None,'unconfirmed'),({**changed,'store':{'id':'another'}},'refreshed'),
                        ({**changed,'cache_hit':True},'refreshed'),(offer,'refreshed')]:
  s.update_check(key,current,status,now(),chosen['version'])
  assert len(s.selected())==1
 s.update_check(key,changed,'refreshed',now(),chosen['version'],preserve_choices=True)
 assert s.selected()[0]['version']==chosen['version']
 assert s.selected()[0]['current']['price_rub']==92.99
 s.update_check(key,changed,'refreshed',now(),chosen['version'])
 assert s.selected()==[]
 assert s.report_choices('discount')[key]['disposition']=='archive'
 ledger=Ledger(tmp_path)
 assert len(ledger.pending()['wishlist_events'])==len(ledger.pending()['wishlist_events'])==1
 selected=s.set_choice(key,'wishlist',2)
 assert selected['selected_offer']['price_rub']==92.99
 s.update_check(key,offer,'refreshed',now(),chosen['version'])
 assert len(s.selected())==1


def test_multibuy_selection_requires_the_same_price_quantity_and_card(tmp_path):
 from grocery.models import now

 state = Wishlist(tmp_path)
 promotion = {'price_rub': 70, 'minimum_quantity': 2, 'condition': 'от 2 шт'}
 offer = {**offers()[0], 'observed_at': now(), 'store_context_verified': True,
          'quantity_promotion': promotion}
 key = key_of(offer)
 state.register('multibuy', [offer], 'Акции')
 selected = state.set_choice(key, 'wishlist', 0)
 for current in ({**offer, 'quantity_promotion': {**promotion, 'condition': 'от 2 шт.'}},
                 {**offer, 'quantity_promotion': None, 'price_is_reference_only': True}):
  state.update_check(key, current, 'refreshed', now(), selected['version'])
  assert len(state.selected()) == 1

 current = {**offer, 'quantity_promotion': {**promotion, 'minimum_quantity': 3}}
 state.update_check(key, current, 'refreshed', now(), selected['version'])
 assert state.report_choices('multibuy')[key]['disposition'] == 'archive'


def test_recovery_rechecks_stale_result_but_not_fresh_or_blocked(tmp_path, monkeypatch):
 import asyncio
 from datetime import datetime, timedelta, timezone
 from grocery import wishlist
 from grocery.models import now

 state = Wishlist(tmp_path)
 rows = [{**offers()[0], 'id':str(i), 'regular_price_rub':200, 'observed_at':now(),
          'store_context_verified':True} for i in range(4)]
 for row in rows[:3]:
  row['store'] = {**row['store'], 'name':'Магнит'}
 token = state.register('recovery', rows, 'Желаемое')
 state.import_selection('recovery', token, [key_of(o) for o in rows], 1)
 calls = []
 old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()

 async def refresh(engine, items, request, *, budget_seconds):
  calls.append([o.id for o in items])
  return {'items':[
   {'current':o.model_copy(update={'observed_at':old if o.id=='0' and len(calls)==1 else now()}).model_dump()
      if o.id!='2' else None,
    'status':'refreshed' if o.id!='2' else 'network_blocked','checked_at':now()}
   for o in items]}

 monkeypatch.setattr(wishlist, 'refresh', refresh)
 versions = {r['key']:r['version'] for r in state.selected()}
 result = asyncio.run(state.check(None, preserve_choices=True))
 assert calls == [['0','1','2'],['0']]
 assert result['recovery'] == {'needed':1,'retried':1,'resolved':1}
 assert result['check_summary']['selected_at_start']==4
 assert result['check_summary']['read']==2
 assert result['check_summary']['outcomes'][key_of(rows[2])]=='network_blocked'
 assert {r['key']:r['version'] for r in state.selected()} == versions
 assert next(r for r in result['items'] if r['original']['id']=='0')['observation']['state']=='fresh'
 assert next(r for r in result['items'] if r['original']['id']=='3')['check_status']=='invalid_saved_offer'
