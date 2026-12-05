import json
import pytest
from grocery.wishlist import Wishlist,key_of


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


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome',['confirmed','rate_limited','missing_title'])
async def test_due_wishlist_prices_use_exact_cards_and_resume_existing_job(tmp_path,monkeypatch,outcome):
    from datetime import datetime, timedelta, timezone

    import httpx
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.models import Offer, Store
    from grocery.wishlist import install

    clock = datetime.now(timezone.utc)
    store = Store(id='56123',name='Магнит',address='Москва, Тестовая улица, 9',latitude=55.8,longitude=37.75)
    def selected(sku, *, expired=True):
        return Offer(source='magnit',id=str(sku),name=f'Сыр контрольный {sku} 200 г',
                     sales_channel='magnit_in_store',store=store,store_context_verified=True,
                     fulfillment='pickup',amount=200,amount_unit='g',price_rub=90,regular_price_rub=120,
                     observed_at=(clock-timedelta(hours=2)).isoformat(),
                     price_valid_until=(clock+timedelta(minutes=-5 if expired else 20)).isoformat(),
                     stock_observed_at=(clock-timedelta(hours=2)).isoformat(),
                     evidence_urls=[f'https://magnit.ru/webgate/v2/goods/{sku}/stores/{store.id}?storetype=1&catalogtype=1']
                     ).model_dump()

    rows = [selected(sku) for sku in range(1010,1017)]
    rows[0].update(price_valid_until=None,quantity_promotion={
        'price_rub':85,'minimum_quantity':2,'condition':'От 2 шт.',
        'requires_loyalty':False,'valid_until':(clock-timedelta(minutes=6)).isoformat()})
    rows += [selected(1017,expired=False),selected(1018) | {'store_context_verified':False},selected(1019)]
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = install(app,engine)
    state = app.state.wishlist
    token = state.register('due-price-check',rows,'Проверка')
    state.import_selection('due-price-check',token,[key_of(row) for row in rows[:-1]],1)
    calls = []

    async def exact_card(url, *, params):
        import re

        match = re.fullmatch(r'https://magnit.ru/webgate/v2/goods/([0-9]+)/stores/56123',url)
        assert match and params=={'storetype':'1','catalogtype':'1'}
        sku = match[1]
        calls.append(sku)
        if outcome=='rate_limited':
            request = httpx.Request('GET',url)
            response = httpx.Response(429,headers={'Retry-After':'1800'},request=request)
            response.raise_for_status()
        card = {'storeCode':store.id,'id':sku,'price':10900,'quantity':4}
        if outcome=='confirmed':
            card['name'] = f'Сыр контрольный {sku} 200 г'
        return card

    monkeypatch.setattr(engine.transport,'json',exact_card)
    headers = {'Idempotency-Key':'magnit-expired-wishlist-fixture'}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as client:
            start = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            terminal = (await client.get('/api/wishlist/jobs/'+start['job_id'])).raise_for_status().json()
            same = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            view = (await client.get('/api/wishlist')).raise_for_status().json()
            if outcome=='rate_limited':
                paused = (await client.post('/api/wishlist/refresh-due-prices',headers={
                    'Idempotency-Key':'next-magnit-expired-wishlist'})).raise_for_status().json()
                assert paused['status']=='backoff' and paused['retry_after']>=clock.timestamp()+1800
    finally:
        await jobs.close()
        await engine.transport.close()

    assert same['job_id']==start['job_id']
    assert calls==(['1010'] if outcome=='rate_limited' else [str(sku) for sku in range(1010,1016)])
    assert terminal['check_summary']['read']==(6 if outcome=='confirmed' else 0)
    assert terminal['check_summary']['selected_at_start']==6
    assert view['counts']=={'wishlist':9,'archive':1,'pending':0}
    first = next(row for row in view['items'] if row['key']==key_of(rows[0]))
    assert first['original']['observed_at']==rows[0]['observed_at']
    assert first['observation']['price_fresh'] is (outcome=='confirmed')
    if outcome=='rate_limited':
        second = next(row for row in view['items'] if row['key']==key_of(rows[1]))
        assert second['checked_at'] is None and not second.get('online_stock_check')
    assert (first['current'] or first['original'])['price_rub']==(109 if outcome=='confirmed' else 90)


@pytest.mark.asyncio
async def test_daily_wishlist_reuses_unchanged_exact_price_but_checks_changed_offer(tmp_path,monkeypatch):
    import sqlite3
    from contextlib import closing
    from datetime import datetime, timedelta, timezone

    import httpx
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.models import Offer, Store
    from grocery.wishlist import install

    clock = datetime.now(timezone.utc)
    store = Store(id='56123',name='Магнит',address='Москва, Тестовая улица, 9',latitude=55.8,longitude=37.75)
    rows = [Offer(source='magnit',id=sku,name=f'Сыр контрольный {sku} 200 г',
                  sales_channel='magnit_in_store',store=store,store_context_verified=True,
                  amount=200,amount_unit='g',price_rub=90,regular_price_rub=120,
                  observed_at=(clock-timedelta(days=2)).isoformat(),
                  evidence_urls=[f'https://magnit.ru/webgate/v2/goods/{sku}/stores/{store.id}?storetype=1&catalogtype=1']
                  ).model_dump() for sku in ('1010','1011','1012')]
    unchanged, changed, unknown_stock = map(key_of, rows)
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = install(app,engine)
    state = app.state.wishlist
    token = state.register('wishlist-parity',rows,'Проверка')
    state.import_selection('wishlist-parity',token,[unchanged,changed,unknown_stock],1)
    calls = []

    async def exact_card(url, *, params):
        sku = url.split('/')[-3]
        assert url.endswith(f'/{sku}/stores/{store.id}') and params=={'storetype':'1','catalogtype':'1'}
        calls.append(sku)
        card = {'storeCode':store.id,'id':sku,'name':f'Сыр контрольный {sku} 200 г',
                'price':10900 if sku=='1011' else 9000,'promotion':{'oldPrice':12000}}
        if sku!='1012':
            card['quantity'] = 4
        return card

    monkeypatch.setattr(engine.transport,'json',exact_card)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as client:
            async def check(path, key):
                start = (await client.post(path,headers={'Idempotency-Key':f'wishlist-parity:{key}'})).raise_for_status().json()
                result = (await client.get('/api/wishlist/jobs/'+start['job_id'])).raise_for_status().json()
                return start['job_id'],result

            _, before = await check('/api/wishlist/refresh-due-prices','background')
            assert calls==['1010','1011','1012'] and before['counts']['wishlist']==3
            old = next(row for row in before['items'] if row['key']==unchanged)
            calls.clear()

            daily = '/api/wishlist/refresh?compact=true&reuse_recent_checks=true'
            job_id, after = await check(daily,'daily')
            same_id, _ = await check(daily,'daily')
            assert same_id==job_id and calls==['1011','1012']
            assert after['check_summary']['outcomes']=={
                unchanged:'reused_recent',changed:'archived_terms_changed',unknown_stock:'refreshed'}
            assert after['check_summary']['reused_recent']==1 and after['check_summary']['unverified']==0
            raw = (await client.get('/api/wishlist')).raise_for_status().json()
            latest = {row['key']:row for row in raw['items']}
            assert latest[unchanged]['disposition']=='wishlist' and latest[changed]['disposition']=='archive'
            assert latest[unchanged]['current']==old['current'] and latest[unchanged]['checked_at']==old['checked_at']
            assert latest[unchanged]['observation']['price_fresh']
            assert latest[unchanged]['observation']['availability_observation']['state']=='available'
            assert latest[unknown_stock]['observation']['availability_observation']['state']=='unknown'
            with closing(sqlite3.connect(state.path)) as db:
                events = [json.loads(row[0]) for row in db.execute('SELECT event FROM removed_deals')]
            assert [(event['key'],event['reason']) for event in events]==[(changed,'terms_changed')]

            _, manual = await check('/api/wishlist/refresh','manual')
            assert calls==['1011','1012','1010','1012']
            assert manual['check_summary']['outcomes']=={unchanged:'refreshed',unknown_stock:'refreshed'}

            async def exact_card_after_deselection(url, *, params):
                response = await client.patch('/api/wishlist/choice',json={
                    'key':unchanged,'version':latest[unchanged]['version'],'disposition':'archive','reason':'not_today'})
                response.raise_for_status()
                return await exact_card(url,params=params)

            monkeypatch.setattr(engine.transport,'json',exact_card_after_deselection)
            _, concurrent = await check(daily,'after-deselection')
            assert calls==['1011','1012','1010','1012','1012']
            assert concurrent['check_summary']['outcomes'][unchanged]=='selection_changed'
            assert concurrent['check_summary']['reused_recent']==0
    finally:
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('quantity,state', [(7,'available'), (0,'unavailable')])
async def test_due_stock_uses_same_queue_and_preserves_independent_price(tmp_path,monkeypatch,quantity,state):
    from datetime import datetime, timedelta, timezone

    import httpx
    from fastapi import FastAPI
    from grocery.engine import Engine
    from grocery.models import Offer, Store
    from grocery.progress import current_progress
    from grocery.wishlist import install

    clock = datetime.now(timezone.utc)
    stock_time = (clock-timedelta(minutes=12)).isoformat()
    price_time = (clock-timedelta(minutes=2)).isoformat()
    store = Store(id='56123',name='Магнит',address='Москва, Тестовая улица, 9',latitude=55.8,longitude=37.75)
    rows = [Offer(source='magnit',id=str(sku),name=f'Сыр контрольный {sku} 200 г', sales_channel='magnit_in_store',
                  store=store,store_context_verified=True,amount=200,amount_unit='g',price_rub=90,regular_price_rub=120,
                  observed_at=price_time,stock=4,availability='confirmed',stock_observed_at=stock_time,
                  stock_evidence='magnit_branch_search',evidence_urls=[
                      f'https://magnit.ru/webgate/v2/goods/{sku}/stores/{store.id}?storetype=1&catalogtype=1'
                  ]).model_dump() for sku in (1010,1011,1012)]
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = install(app,engine)
    wishlist = app.state.wishlist
    token = wishlist.register('due-stock-check',rows,'Проверка')
    wishlist.import_selection('due-stock-check',token,[key_of(row) for row in rows],1)
    calls = []

    async def exact_card(url, *, params):
        _, sku, stores, store_id = url.rsplit('/',3)
        assert stores == 'stores' and store_id == store.id and params == {'storetype':'1','catalogtype':'1'}
        calls.append(sku)
        if sku == '1011':
            httpx.Response(404,request=httpx.Request('GET',url)).raise_for_status()
        return {'storeCode':store.id,'id':sku,'name':f'Сыр контрольный {sku} 200 г','quantity':quantity}

    monkeypatch.setattr(engine.transport,'json',exact_card)
    headers = {'Idempotency-Key':'magnit-expired-stock-fixture'}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as client:
            first = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            done = (await client.get('/api/wishlist/jobs/'+first['job_id'])).raise_for_status().json()
            repeated = (await client.post('/api/wishlist/refresh-due-prices',headers=headers)).raise_for_status().json()
            view = (await client.get('/api/wishlist')).raise_for_status().json()
            following = (await client.post('/api/wishlist/refresh-due-prices',headers={
                'Idempotency-Key':'next-magnit-expired-stock'})).raise_for_status().json()
            await client.get('/api/wishlist/jobs/'+following['job_id'])
        first_key = key_of(rows[0])
        version = next(row['version'] for row in view['items'] if row['key']==first_key)
        checkpoint = {'started_at':clock.isoformat(),'versions':{first_key:version},'attempted':{},'retried':{}}
        progress = current_progress.set({'wishlist_checkpoint':checkpoint,'resumed':True})
        try:
            resumed = await wishlist.check(engine,preserve_choices=True,compact=True,due_prices=True)
        finally:
            current_progress.reset(progress)
    finally:
        await jobs.close()
        await engine.transport.close()

    assert first['job_id'] == repeated['job_id']
    assert calls == ['1010','1011','1012']
    assert resumed['resumed'] and checkpoint['attempted'] == {first_key:'availability_only'}
    assert done['check_summary']['read'] == 0
    assert done['check_summary']['price_read'] == 0
    assert done['check_summary']['availability_read'] == 1
    assert view['counts'] == {'wishlist':3,'archive':0,'pending':0}
    items = {row['original']['id']:row for row in view['items']}
    quote = items['1010']['observation']
    assert quote['availability_observation']['state'] == state
    assert quote['availability_observation']['observed_at'] > stock_time
    assert quote['price_observed_at'] == price_time
    assert quote['price_observation_fresh']
    assert quote['price_fresh'] is (state=='available')
    failure = items['1011']['observation']
    assert failure['price_fresh'] and failure['price_observed_at'] == price_time
    assert failure['availability_observation']['state'] == 'unknown'
    assert failure['availability_observation']['reported_state'] == 'available'
    assert failure['availability_observation']['observed_at'] == stock_time
    assert not failure['physical_stock_guaranteed']


@pytest.mark.asyncio
async def test_due_wishlist_resume_keeps_result_committed_before_job_checkpoint(tmp_path,monkeypatch):
    from grocery import wishlist
    from grocery.models import now
    from grocery.progress import current_progress

    state = Wishlist(tmp_path)
    first, second = [offer | {'store':offer['store'] | {'name':'Магнит'}} for offer in offers()]
    token = state.register('resume', [first,second], 'Проверка')
    keys = [key_of(first),key_of(second)]
    state.import_selection('resume', token, keys, 1)
    selected = state.selected()
    versions = {row['key']:row['version'] for row in selected}
    started = now()
    stamp = now()
    state.update_check(keys[0],{**first,'observed_at':stamp},'refreshed',stamp,versions[keys[0]])
    calls = []

    async def read_only_second(_engine,items,_request,**_options):
        calls.extend(offer.id for offer in items)
        return {'items':[{'status':'unconfirmed','checked_at':now()}]}

    monkeypatch.setattr(wishlist,'refresh',read_only_second)
    checkpoint = {'started_at':started,'versions':versions,'attempted':{},'retried':{}}
    saved = current_progress.set({'wishlist_checkpoint':checkpoint,'resumed':True})
    try:
        reply = await state.check(None,preserve_choices=True,compact=True,due_prices=True)
    finally:
        current_progress.reset(saved)
    assert calls==['12'] and reply['resumed']
    assert checkpoint['attempted']=={keys[0]:'refreshed',keys[1]:'unconfirmed'}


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


def test_weight_promotion_selection_tracks_changed_weight_threshold(tmp_path):
 from grocery.models import now
 state = Wishlist(tmp_path)
 offer = offers()[0] | {'name':'Яблоки тестовые','price_rub':100,'price_basis':'kg',
                       'amount':None,'amount_unit':'unknown','observed_at':now(),'store_context_verified':True,
                       'weight_promotion':{'price_rub_per_kg':90,'minimum_weight_g':1000,'condition':'От 1 кг'}}
 key = key_of(offer)
 state.register('weight',[offer],'Скидки')
 choice = state.set_choice(key,'wishlist',0,report_id='weight')
 assert state.update_check(key,offer,'refreshed',now(),choice['version']) == 'refreshed'
 changed = offer | {'weight_promotion':offer['weight_promotion'] | {'minimum_weight_g':2000,'condition':'От 2 кг'}}
 assert state.update_check(key,changed,'refreshed',now(),choice['version']) == 'archived_terms_changed'
 assert not state.selected()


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
