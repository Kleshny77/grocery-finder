from copy import deepcopy
from datetime import datetime, timedelta, timezone
from grocery.models import now

from grocery.wishlist_map import store_map


def test_map_counts_fresh_prices_catalog_and_field_evidence_independently():
    stamp=now()
    root=dict(source='a',id='native',latitude=55.8,longitude=37.76,address='Дом 1',
              has_dated_price_example=True,observed_at=stamp)
    inventory={'stores':[root,dict(root,id='alias',canonical_store_id='native', verified_identity={'record_id':'alias'}),
                         dict(source='a',id='unmapped',address='Дом 2')],
               'chains':[{'source':'a','name':'А'}]}
    progress=[{'source':'a','store':{'id':'alias'},'scope':'search_results','fresh':True,
               'complete':True,'last_attempt_at':123}]
    states={'key':{'last_report':{'kind':'checkout_mismatch','reported_at':stamp,
                                 'identity':['a','direct','alias','sku']}}}
    view={'items':[],'counts':{}}
    result=store_map(view,inventory,depths=progress,field_states=states)
    c=result['counts']
    assert c['required_stores']==2 and c['required_with_prices']==c['required_with_recent_prices']==1
    assert c['required_with_completed_catalog']==0 and c['required_with_field_confirmation']==1
    assert result['full_assortment_verified'] is False
    assert result['unmapped_stores'][0]['id']=='unmapped'
    assert result['stores'][0]['catalog_progress']==progress
    progress[0]['scope']='published_catalog'
    assert store_map(view,inventory,depths=progress)['counts']['required_with_completed_catalog']==1


def test_map_merges_verified_branch_aliases_and_keeps_original_reviewed_store():
    rows = [dict(source='a', id='native', address='Дом 1', latitude=55.8, longitude=37.76,
                 distance_m=100, has_dated_price_example=True, observed_at='2026-11-16T10:00:00Z'),
            dict(source='a', id='publisher', canonical_store_id='native', address='Дом 1',
                 latitude=55.8, longitude=37.76, distance_m=100, verified_identity={'record_id':'publisher'})]
    inv = {'stores':rows, 'chains':[{'source':'a','name':'Сеть'}], 'mandatory_progress':{}}
    view = {'counts':{'wishlist':1,'archive':1,'pending':1}, 'items':[]}
    for i,status in enumerate(['wishlist','archive','pending']):
        view['items'].append(dict(report_id='r', disposition=status,
            original={'source':'a','name':str(i),'store':{'id':'publisher'}},
            current={'source':'a','name':'Updated','store':{'id':'different'}}))
    before = deepcopy((view,inv))
    result = store_map(view, inv)
    assert len(result['stores']) == 1
    point = result['stores'][0]
    assert point['id'] == 'native' and point['reviewed'] == 2
    assert point['wishlist'] == point['archive'] == point['pending'] == 1
    assert len(point['products']) == 2
    assert result['counts']['reviewed_products'] == 2
    assert point['price_evidence_by_scope'] == {}
    assert (view,inv) == before


def test_price_scope_examples_follow_verified_aliases_and_keep_expiration():
    clock = datetime.now(timezone.utc)
    direct_stamp = (clock - timedelta(days=2)).isoformat()
    promo_stamp = (clock - timedelta(hours=2)).isoformat()
    older_promo = (clock - timedelta(hours=3)).astimezone(timezone(timedelta(hours=3))).isoformat()
    promo = {'observed_at':promo_stamp, 'sales_channel':'edadeal', 'validity':'expired'}
    root = dict(source='a', id='native', address='Дом 1', latitude=55.8, longitude=37.76,
                price_evidence_by_scope={'branch_catalog':{'observed_at':direct_stamp,'sales_channel':'direct'},
                                         'promotions':promo})
    alias = {**root, 'id':'publisher', 'canonical_store_id':'native', 'verified_identity':{'record_id':'publisher'},
             'price_evidence_by_scope':{
                 'promotions':{**promo,'observed_at':older_promo,'validity':'within_published_period'},
                 'online_pickup':{'observed_at':promo_stamp, 'sales_channel':'lenta_online_pickup'}}}
    other = {**root, 'id':'unverified', 'canonical_store_id':'native', 'price_evidence_by_scope':{
        'store_scanner':{'observed_at':promo_stamp, 'sales_channel':'auchan_store_scanner'}}}
    inventory = {'stores':[root, alias, other], 'chains':[{'source':'a','name':'А'}]}

    result = store_map({'items':[], 'counts':{}}, inventory)
    assert result['counts']['required_stores'] == 2
    points = {row['id']:row for row in result['stores']}
    assert points['native']['price_evidence_by_scope'] == {
        'branch_catalog':{'observed_at':direct_stamp, 'sales_channel':'direct', 'validity':'unknown', 'within_24h':False},
        'promotions':{**promo, 'within_24h':True},
        'online_pickup':{'observed_at':promo_stamp, 'sales_channel':'lenta_online_pickup',
                         'validity':'unknown', 'within_24h':True},
    }
    assert list(points['unverified']['price_evidence_by_scope']) == ['store_scanner']


def test_inactive_channels_stay_visible_outside_required_coverage():
    stamp = now()
    stores = [dict(source=source, id=source, address='Дом 1', latitude=55.8, longitude=37.76,
                   has_dated_price_example=True, observed_at=stamp) for source in ('active','old','redirect')]
    chains = [{'source':'active','name':'Активная сеть'},
              {'source':'old','name':'Закрытая сеть','policy':{'coverage_scope':'closed'}},
              {'source':'redirect','name':'Другой канал','policy':{'coverage_scope':'redirected'}}]
    result = store_map({'items':[], 'counts':{}}, {'stores':stores,'chains':chains})
    points = {row['id']:row for row in result['stores']}
    assert result['counts']['known_registry_branches'] == 3
    assert result['counts']['required_stores'] == result['counts']['required_with_prices'] == 1
    assert points['active']['required']
    assert points['old']['policy_scope'] == 'closed' and not points['old']['required']
    assert points['redirect']['policy_scope'] == 'redirected' and not points['redirect']['required']


def test_unshown_is_distinct_from_missing_price_and_exclusions_keep_reviewed_history():
    rows = []
    for code,source,priced,closed in [('new','a',True,False),('gap','a',False,False),
                                      ('closed','a',False,True),('deferred','b',False,False)]:
        rows.append(dict(source=source,id=code,address=code,latitude=55.8,longitude=37.76,
            distance_m=100,has_dated_price_example=priced,observed_at='2026-11-16T10:00:00Z',
            goal_excluded_closed=closed))
    inv={'stores':rows,'chains':[{'source':'a','name':'А'},{'source':'b','name':'Б'}],
         'mandatory_progress':{'deferred_sources':{'b':'Б'},'closed_branches_excluded':1}}
    view={'counts':{'wishlist':1,'archive':0,'pending':0},'items':[
        {'report_id':'r','disposition':'wishlist','original':{'source':'a','name':'Товар','store':{'id':'closed'}}}]}
    r=store_map(view, inv)
    assert r['counts']['required_stores'] == r['counts']['required_unshown'] == 2
    assert r['counts']['required_without_prices'] == 1
    assert r['counts']['reviewed_stores'] == 1
    assert next(s for s in r['stores'] if s['id']=='closed')['wishlist'] == 1


def test_coverage_map_keeps_native_banner_scope_and_later_failed_attempt_without_reviewed_products():
    from grocery.coverage import merge_observations
    row = dict(source='magnit',id='431066',address='Москва, Контрольная улица, 9',
               latitude=55.822,longitude=37.641,distance_m=0,evidence='queried',observed_at=None)
    attempt = {'state':'unavailable', 'observed_at':'2026-11-16T04:00:00Z', 'query':'молоко'}
    journal = {'branches':{'magnit:431066':dict(source='magnit', store_id='431066',
        store={**row, 'name':'Заряд от Магнита'}, last_attempt=attempt,
        last_price_example=dict(id='sku', name='Вода', price_rub=50,
            price_is_reference_only=False, sales_channel='magnit_in_store',
            observed_at='2026-11-16T00:00:00Z'))}}
    inventory = dict(stores=[row],latitude=row['latitude'],longitude=row['longitude'],radius_m=3000,
                     chains=[{'source':'magnit','name':'Магнит'}], mandatory_progress={})
    merge_observations(inventory, journal)
    row['has_dated_price_example'] = True
    result = store_map({'items':[], 'counts':{'wishlist':0,'archive':0,'pending':0}}, inventory)
    point = result['stores'][0]
    assert point['name'] == 'Заряд от Магнита' and point['chain_name'] == 'Магнит'
    assert point['last_attempt'] == attempt
    assert point['price_example_at'] == '2026-11-16T00:00:00Z'
    assert point['catalog_scopes'] == ['Адресный каталог магазина']
    assert point['price_evidence_by_scope'] == {
        'branch_catalog':{'observed_at':'2026-11-16T00:00:00Z', 'sales_channel':'magnit_in_store',
                          'validity':'unknown', 'within_24h':False},
    }
    assert result['counts']['required_with_prices'] == 1
    assert result['counts']['reviewed_stores'] == 0


def test_map_shows_address_hint_for_osm_placeholder_without_counting_a_price():
    from grocery.coverage import coverage_inventory

    inventory = coverage_inventory(observations={})
    result = store_map({'items':[], 'counts':{'wishlist':0,'archive':0,'pending':0}}, inventory)
    point = next(p for p in result['stores'] if p['id']=='osm:node:13293687502')
    assert point['address'] == 'Ориентир · Тагильская улица, 3 к2'
    assert 'Q587' in point['unverified_location_hint']['basis']
    assert point['required'] and not point['has_price_example']
