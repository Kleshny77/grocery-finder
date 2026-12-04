import json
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
