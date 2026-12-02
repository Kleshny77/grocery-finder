from copy import deepcopy
from grocery.models import now

from grocery.wishlist_map import store_map


def test_map_counts_fresh_prices_catalog_and_field_evidence_independently():
    stamp=now()
    root=dict(source='a',id='native',latitude=55.8,longitude=37.76,address='Дом 1',
              has_dated_price_example=True,observed_at=stamp)
    inventory={'stores':[root,dict(root,id='alias',canonical_store_id='native'),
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
    assert result['unmapped_stores'][0]['id']=='unmapped'
    assert result['stores'][0]['catalog_progress']==progress
    progress[0]['scope']='published_catalog'
    assert store_map(view,inventory,depths=progress)['counts']['required_with_completed_catalog']==1


def test_map_merges_verified_branch_aliases_and_keeps_original_reviewed_store():
    rows = [dict(source='a', id='native', address='Дом 1', latitude=55.8, longitude=37.76,
                 distance_m=100, has_dated_price_example=True, observed_at='2026-11-16T10:00:00Z'),
            dict(source='a', id='publisher', canonical_store_id='native', address='Дом 1',
                 latitude=55.8, longitude=37.76, distance_m=100)]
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
    assert (view,inv) == before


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
    row = dict(source='magnit', id='431066', address='Амурская, 1 к1',
               latitude=55.806171, longitude=37.75007, evidence='queried', observed_at=None)
    attempt = {'state':'unavailable', 'observed_at':'2026-11-16T04:00:00Z', 'query':'молоко'}
    journal = {'branches':{'magnit:431066':dict(source='magnit', store_id='431066',
        store={**row, 'name':'Заряд от Магнита'}, last_attempt=attempt,
        last_price_example=dict(id='sku', name='Вода', price_rub=50,
            price_is_reference_only=False, sales_channel='magnit_in_store',
            observed_at='2026-11-16T00:00:00Z'))}}
    inventory = dict(stores=[row], latitude=55.807946, longitude=37.770277, radius_m=3000,
                     chains=[{'source':'magnit','name':'Магнит'}], mandatory_progress={})
    merge_observations(inventory, journal)
    row['has_dated_price_example'] = True
    result = store_map({'items':[], 'counts':{'wishlist':0,'archive':0,'pending':0}}, inventory)
    point = result['stores'][0]
    assert point['name'] == 'Заряд от Магнита' and point['chain_name'] == 'Магнит'
    assert point['last_attempt'] == attempt
    assert point['price_example_at'] == '2026-11-16T00:00:00Z'
    assert point['catalog_scopes'] == ['Адресный каталог · magnit_in_store']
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
