import json

from grocery import coverage


def example(stamp):
    return dict(id='sku', name='Молоко 1 л', price_rub=100,
                price_is_reference_only=False, observed_at=stamp)


def test_price_history_does_not_turn_connector_code_or_stock_into_price_coverage(tmp_path, monkeypatch):
    rows=[]
    for i,(source,evidence,stamp) in enumerate([
        ('working','sample_prices','2026-11-15T01:00:00+00:00'),
        ('working','historical_sample','2026-11-14T01:00:00+00:00'),
        ('working','map_candidate',None),
        ('prepared','official_locator',None),
        ('stock','inventory_only','2026-11-15T01:00:00+00:00'),
        ('unknown','sample_prices',None),
        ('unknown','sample_prices','not-a-date'),
    ]):
        rows.append(dict(source=source,id=str(i),address='Адрес '+str(i),distance_m=100,
                         latitude=55.8,longitude=37.76,evidence=evidence,observed_at=stamp,
                         last_price_example=example(stamp) if source=='working' else None))
    data=dict(stores=rows,note='Часть точек не подтверждена',generated_at='2026-11-15',
              inventory_complete=False,catalog_complete=False,coverage_percent=None)
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps(data))
    monkeypatch.setattr(coverage,'Path',lambda _: tmp_path/'coverage.py')
    result=coverage.coverage_inventory([
        dict(id='working',name='Сеть',catalog_implemented=True,readiness='stale',
             readiness_label='Устарело',observed_at='2026-11-15T01:00:00+00:00',data_stale=True),
        dict(id='prepared',catalog_implemented=True,readiness='not_checked')])
    progress=result['audit_progress']
    assert progress['known_points']==7
    assert progress['points_with_dated_price_examples']==2
    assert progress['points_without_price_examples']==5
    assert progress['networks_with_price_examples']==1
    assert progress['networks_without_price_examples']==3
    assert progress['dated_price_example_percent'] == 28.6
    assert progress['target_percent'] == 100
    assert progress['additional_price_records_to_target'] == 5
    assert progress['source_identity_records'] == 6
    assert result['coverage_percent'] is None and result['catalog_complete'] is False
    prepared=next(c for c in result['chains'] if c['source']=='prepared')
    assert prepared['catalog_implemented'] and prepared['price_example_points']==0
    assert not prepared['full_assortment_verified']
    working=next(c for c in result['chains'] if c['source']=='working')
    assert working['last_check']['stale'] is True
    assert all('action' in row for row in result['next_steps'])


def test_real_inventory_counts_reconcile_without_claiming_full_assortment():
    data=coverage.coverage_inventory()
    stats=data['audit_progress']
    assert stats['points_with_dated_price_examples']+stats['points_without_price_examples']==data['point_count']
    assert sum(c['price_example_points'] for c in data['chains'])==stats['points_with_dated_price_examples']
    assert sum(c['without_price_example_points'] for c in data['chains'])==stats['points_without_price_examples']
    assert sum(c['unique_branches_with_recent_prices'] for c in data['chains'])==stats['unique_price_examples_observed_within_24h']
    mandatory=data['mandatory_progress']
    for metric, total in [('with_prices','with_dated_price_examples'),
                          ('with_recent_prices','with_price_examples_within_24h'),
                          ('without_prices','without_price_examples')]:
        assert sum(c['mandatory_branches_'+metric] for c in data['chains'])==mandatory[total]
    assert data['coverage_percent'] is None
    assert data['inventory_complete'] is False
    assert not any(c['full_assortment_verified'] for c in data['chains'])


def test_official_avokado_directory_keeps_price_scope_and_mandatory_cohort(tmp_path):
    unavailable = tmp_path / 'avokado-official-directory.json'
    unavailable.write_text('{}')
    observations = {'branches':{},'networks':{}}
    before = coverage.coverage_inventory(observations=observations,runtime=tmp_path)
    unavailable.unlink()
    after = coverage.coverage_inventory(observations=observations,runtime=tmp_path)

    checks = {row['address']:row['official_directory_check'] for row in after['stores']
              if row['source']=='avokado' and 'official_directory_check' in row}
    exact = checks['Москва, Борисовская улица, 18']
    assert exact['state']=='matched' and exact['candidates'][0]['code']=='148214'
    assert checks['Москва, Монтажная улица, 9с1']['state']=='same_building_candidate'
    assert checks['Москва, Советская улица, 80, стр. 10']['state']=='different_building'
    assert after['audit_progress']==before['audit_progress']
    assert after['mandatory_progress']==before['mandatory_progress']
    assert after['avokado_directory']['checks_by_status']=={
        'different_building':1,'matched':1,'same_building_candidate':1}
    html = coverage.coverage_html(observations=observations,runtime=tmp_path)
    assert 'Справочник «Авокадо»' in html and '148214' in html


def test_official_avokado_directory_checked_address_does_not_follow_store_id_after_move(tmp_path):
    moved = {'source':'avokado','id':'3f5bc467-c9f5-4cc6-a8d5-4cd5ff1b9a6a',
             'address':'Москва, Борисовская улица, 19'}

    result = coverage.attach_avokado_directory([moved],tmp_path)

    assert 'official_directory_check' not in moved
    assert result['checks_by_status']=={}


def test_price_scopes_keep_promo_pickup_and_direct_history_separate(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    clock = datetime.now(timezone.utc)
    historical = (clock - timedelta(days=2)).isoformat()
    recent = (clock - timedelta(minutes=45)).isoformat()
    expired = (clock - timedelta(minutes=15)).isoformat()
    future = (clock + timedelta(minutes=20)).isoformat()
    base = dict(address='Тестовая улица, 4', distance_m=0, latitude=55.8, longitude=37.76,
                evidence='official_locator', observed_at=None)
    rows = [dict(base,source='pyaterochka',id='A'),dict(base,source='chizhik',id='B'),
            dict(base,source='lenta',id='C'),dict(base,source='vkusvill',id='D'),
            dict(base,source='yarche',id='E'),
            dict(base,source='magnit',id='F',last_price_example={**example(recent),'sales_channel':'magnit_in_store'})]
    data = dict(stores=rows, address='Домашняя зона', latitude=55.8, longitude=37.76,
                radius_m=1000, note='', generated_at=recent)
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps(data))
    monkeypatch.setattr(coverage, 'Path', lambda _:tmp_path/'coverage.py')

    direct = {**example(historical),'sales_channel':'direct'}
    promo = {**example(recent),'sales_channel':'edadeal','price_valid_until':expired}
    pickup = {**example(recent),'sales_channel':'lenta_online_pickup'}
    program = {**example(recent),'sales_channel':'vkusvill_base_basket'}
    native_promo = {**example(recent),'sales_channel':'direct','price_context_method':'retailer_branch_promotion_feed'}
    journal = {'branches': {row['id']: {
        'source':row['source'], 'store_id':row['id'], 'store':row, 'last_price_example':sample}
        for row, sample in zip(rows, (promo, promo, pickup, program, native_promo))}}
    journal['branches']['A']['last_prices_by_channel'] = {
        'direct':direct, 'edadeal':promo,
        'yandex_eda':{**example(recent),'sales_channel':'yandex_eda'},
    }
    journal['branches']['B']['last_promotion_read'] = {
        'state':'no_matches', 'observed_at':recent, 'price_scope':'promotions', 'sales_channel':'edadeal',
    }
    sources=[dict(id='pyaterochka',name='Пятёрочка',observed_at=future,checked_query='молоко',
                  checked_address='Другая зона',checked_radius_m=2000,
                  branch_checks=[dict(store_id='A'),dict(store_id='outside')])]
    result=coverage.coverage_inventory(sources, observations=journal)

    found = {row['id']:row for row in result['stores']}
    assert found['A']['last_price_example']['sales_channel']=='edadeal'
    assert found['A']['price_evidence_by_scope']['branch_catalog']['observed_at']==historical
    assert found['A']['price_evidence_by_scope']['promotions']['validity']=='expired'
    assert found['A']['price_evidence_by_scope']['promotions']['within_24h']
    assert found['A']['assortment_scope']=='not_proven_complete'
    assert found['B']['assortment_scope']=='promotions'
    assert found['F']['price_evidence_by_scope']=={}
    chain = next(chain for chain in result['chains'] if chain['source']=='pyaterochka')
    assert chain['current_branch_checks']==[dict(store_id='A')]
    assert chain['last_check']['matches_inventory_zone'] is False
    counts=result['mandatory_progress']
    assert counts['with_dated_prices_by_scope']=={
        'promotions':3,'branch_catalog':1,'online_pickup':1,'limited_program':1,'store_scanner':0,'unknown':0}
    assert counts['with_promotion_read']==1
    assert counts['with_promotions_only']==2
    assert counts['with_branch_catalog_price_within_24h']==0
    assert counts['without_branch_catalog_prices']==5
    assert result['coverage_percent'] is None and not result['catalog_complete']
    assert 'Последний поиск сети в другой зоне' in coverage.coverage_html(sources,observations=journal)


def test_locator_alias_requires_same_official_id_address_and_coordinates():
    base = dict(source='avoska', id='map:36', address='Щелковское шоссе, д.57, корп.1',
                latitude=55.810547, longitude=37.791028, evidence='official_locator', url='locator')
    observed = dict(base, id='official:36', address='Москва, Щелковское шоссе, д.57, корп.1',
                    evidence='sample_prices', observed_at='2026-11-16T01:00:00Z',
                    last_price_example=example('2026-11-16T01:00:00Z'), last_attempt={'state': 'offers'})
    rows = coverage.merge_locator_aliases([base.copy(), observed.copy()])
    assert len(rows) == 1 and rows[0]['id'] == 'official:36'
    assert rows[0]['identity_aliases'] == ['map:36', 'official:36']
    assert rows[0]['last_price_example']['price_rub'] == 100
    assert rows[0]['last_attempt']['state'] == 'offers'
    for change in ({'id': 'official:37'}, {'latitude': 55.8106}, {'address': 'Щелковское шоссе, 57 к2'}):
        assert len(coverage.merge_locator_aliases([base.copy(), {**observed, **change}])) == 2


def test_reported_closure_stays_in_inventory_and_does_not_raise_coverage(tmp_path, monkeypatch):
    base = dict(source='chain', address='Москва, улица, 1', latitude=55.8,
                longitude=37.76, distance_m=100, evidence='map_candidate', observed_at=None)
    rows = [dict(base, id='closed', operation_observation={
                'status':'reported_closed', 'label':'Карта сообщает: закрыт',
                'note':'Требует независимого подтверждения', 'observed_at':'2026-11-16T01:00:00Z'}),
            dict(base, id='priced', evidence='sample_prices', observed_at='2026-11-16T01:00:00Z',
                 last_price_example=example('2026-11-16T01:00:00Z'))]
    data = dict(stores=rows, generated_at='2026-11-16', note='Часть каталога',
                inventory_complete=False, catalog_complete=False, coverage_percent=None)
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps(data))
    monkeypatch.setattr(coverage, 'Path', lambda _:tmp_path/'coverage.py')
    result = coverage.coverage_inventory(observations={})
    assert result['audit_progress']['unique_known_branches'] == 2
    assert result['audit_progress']['unique_branch_price_example_percent'] == 50
    assert not result['stores'][0]['has_dated_price_example']
    assert 'Карта сообщает: закрыт' in coverage.coverage_html()


def test_user_exclusion_keeps_original_record_and_explains_scope_change(tmp_path, monkeypatch):
    base = dict(address='Адрес', latitude=55.8, longitude=37.76, distance_m=100,
                evidence='map_candidate', observed_at=None)
    data = dict(stores=[dict(base, source='buhanka', id='bakery'),
                       dict(base, source='chain', id='grocery')], generated_at='2026-11-16',
                note='Часть каталога', inventory_complete=False, catalog_complete=False, coverage_percent=None)
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps(data))
    monkeypatch.setattr(coverage, 'Path', lambda _:tmp_path/'coverage.py')
    result = coverage.coverage_inventory(observations={})
    assert result['audit_progress']['known_points'] == 1
    assert result['audit_progress']['user_excluded_records'] == 1
    assert result['audit_progress']['inventory_records_including_user_exclusions'] == 2
    assert result['excluded_store_records'][0]['id'] == 'bakery'
    assert result['audit_progress']['points_with_dated_price_examples'] == 0
    assert 'Исключения не являются новыми подключениями' in coverage.coverage_html()


def test_reviewed_map_identity_does_not_create_a_price_or_survive_a_moved_store():
    point = dict(source='chain', id='osm:node:123', address='Адрес не указан в OSM',
                 latitude=55.8, longitude=37.76, evidence='map_candidate', observed_at=None)
    target = dict(source='chain', id='A1', address='Москва, Амурская улица, 1А к3',
                  latitude=55.8001, longitude=37.7601, evidence='sample_prices',
                  observed_at='2026-11-16T00:00:00Z', last_price_example=example('2026-11-16T00:00:00Z'))
    proof = dict(source='chain', record_id=point['id'], catalog_store_id=target['id'],
                 catalog_address=target['address'], map_latitude=point['latitude'],
                 map_longitude=point['longitude'], catalog_latitude=target['latitude'],
                 catalog_longitude=target['longitude'],
                 verification_method='osm_point_within_addressed_building_and_unique_same_brand_catalog_address')
    rows = [point.copy(), target.copy()]
    coverage.apply_verified_map_identities(rows, [proof])
    assert rows[0]['canonical_store_id'] == 'A1'
    assert rows[0]['canonical_has_dated_price_example'] is True
    assert rows[0]['evidence'] == 'map_candidate' and rows[0]['observed_at'] is None
    assert coverage.has_price_example(rows[0]) is False
    for address in ('г Москва, Амурская улица, 1А к3', 'г. Москва, Амурская улица, 1А к3',
                    'город Москва, Амурская улица, 1А к3'):
        rows = [point.copy(), {**target, 'address': address}]
        coverage.apply_verified_map_identities(rows, [proof])
        assert rows[0]['canonical_store_id'] == 'A1'
    for change in ({'address': 'Москва, Амурская улица, 1А к4'}, {'latitude': 55.81},
                   {'source': 'other'}, {'identity_conflict': True}):
        rows = [point.copy(), {**target, **change}]
        coverage.apply_verified_map_identities(rows, [proof])
        assert 'verified_identity' not in rows[0]


def test_two_catalog_channels_count_as_one_branch_even_when_only_alias_has_price(tmp_path, monkeypatch):
    base=dict(source='dixy',address='Москва, Щёлковское шоссе, 6',latitude=55.80417,
              longitude=37.7605,distance_m=500,evidence='official_locator',observed_at=None)
    native=dict(base,id='5387')
    publisher=dict(base,id='edadeal:1',evidence='sample_prices',observed_at='2026-11-16T01:00:00Z',
                   last_price_example=example('2026-11-16T01:00:00Z'))
    other=dict(base,id='OTHER',address='Москва, другой дом')
    data=dict(stores=[native,publisher,other],generated_at='2026-11-16',inventory_complete=False,catalog_complete=False,coverage_percent=None)
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps(data))
    proof=dict(source='dixy',record_id='edadeal:1',catalog_store_id='5387',
        record_address=base['address'],catalog_address=base['address'],map_latitude=base['latitude'],
        map_longitude=base['longitude'],catalog_latitude=base['latitude'],catalog_longitude=base['longitude'],
        verification_method='reviewed_native_and_publisher_same_branch_address')
    (tmp_path/'verified-store-identities.json').write_text(json.dumps([proof]))
    monkeypatch.setattr(coverage,'Path',lambda _:tmp_path/'coverage.py')
    stats=coverage.coverage_inventory()['audit_progress']
    assert stats['known_points']==3 and stats['points_with_dated_price_examples']==1
    assert stats['verified_duplicate_channel_records']==1 and stats['verified_duplicate_map_records']==0
    assert stats['unique_known_branches']==2 and stats['unique_branches_with_dated_price_examples']==1
    assert stats['unique_branch_price_example_percent']==50


def test_price_coverage_requires_a_real_dated_price_not_a_label_or_future_stamp():
    from datetime import datetime, timedelta, timezone
    stamp='2026-11-15T01:00:00Z'
    row=dict(evidence='sample_prices',observed_at=stamp)
    assert not coverage.has_price_example(row)
    row['last_price_example']=example(stamp)
    assert coverage.has_price_example(row)
    for change in ({'price_rub':0}, {'price_rub':float('nan')}, {'price_is_reference_only':True},
                   {'id':''}, {'name':''}, {'observed_at':'2026-11-14T01:00:00Z'}):
        assert not coverage.has_price_example({**row,'last_price_example':{**row['last_price_example'],**change}})
    future=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
    assert not coverage.has_price_example({**row,'observed_at':future,'last_price_example':example(future)})


def test_building_address_correction_requires_reviewed_business_evidence():
    point=dict(source='chain',id='osm:node:1',address='Unknown',latitude=55.8,longitude=37.76,
               evidence='map_candidate',observed_at=None)
    target=dict(point,id='A',address='Москва, улица, 1')
    proof=dict(source='chain',record_id=point['id'],catalog_store_id='A',catalog_address=target['address'],
        map_latitude=55.8,map_longitude=37.76,catalog_latitude=55.8,catalog_longitude=37.76,
        verification_method='reviewed_same_building_and_current_business_card',both_points_in_building=True,
        unique_catalog_store_in_building='A',resolution_note='Independently reviewed address correction',
        independent_business={'status':'open','address':target['address'],'url':'https://yandex.ru/maps/org/1/'})
    rows=[point.copy(),target.copy()];coverage.apply_verified_map_identities(rows,[proof])
    assert rows[0]['canonical_store_id']=='A'
    assert not rows[0]['canonical_has_dated_price_example']
    for change in ({'both_points_in_building':False},{'unique_catalog_store_in_building':'B'},
                   {'independent_business':{}},{'resolution_note':''},{'catalog_address':'Другой адрес'}):
        rows=[point.copy(),target.copy()];coverage.apply_verified_map_identities(rows,[{**proof,**change}])
        assert 'canonical_store_id' not in rows[0]


def test_deferred_network_changes_goal_not_inventory_or_price_proof(tmp_path, monkeypatch):
    monkeypatch.setattr(coverage, 'DEFERRED_CONNECTION_SOURCES', {'deferred':'Отложенная сеть'})
    stamp='2026-11-16T01:00:00Z'
    base=dict(address='Адрес',latitude=55.8,longitude=37.76,distance_m=100,evidence='map_candidate',observed_at=None)
    rows=[dict(base,source='required',id='priced',evidence='sample_prices',observed_at=stamp,last_price_example=example(stamp)),
          dict(base,source='required',id='missing'),dict(base,source='deferred',id='missing')]
    data=dict(stores=rows,generated_at='2026-11-16',note='Часть каталога',inventory_complete=False,catalog_complete=False,
              coverage_percent=None,coverage_goal={'deferred_sources':{'deferred':'Отложенная сеть'}})
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps(data))
    monkeypatch.setattr(coverage,'Path',lambda _:tmp_path/'coverage.py')
    result=coverage.coverage_inventory(observations={})
    assert result['audit_progress']['unique_known_branches']==3
    assert result['audit_progress']['unique_branches_with_dated_price_examples']==1
    assert result['mandatory_progress']['known_branches']==2
    assert result['mandatory_progress']['with_dated_price_examples']==1
    assert result['mandatory_progress']['without_price_examples']==1
    assert result['mandatory_progress']['deferred_branches']==1
    assert not result['mandatory_progress']['full_assortment_verified']
    assert len(result['stores'])==3
    assert result['next_steps'][-1]['mandatory'] is False


def test_closed_goal_exclusion_preserves_inventory_conflicts_and_newer_prices(tmp_path, monkeypatch):
    monkeypatch.setattr(coverage, 'DEFERRED_CONNECTION_SOURCES', {'deferred':'Отложенная сеть'})
    stamp = '2026-11-16T01:00:00Z'
    base = dict(source='required', address='Адрес', latitude=55.8, longitude=37.76,
                distance_m=100, evidence='map_candidate', observed_at=None)
    closed = dict(status='reported_closed', observed_at=stamp, url='https://yandex.ru/maps/org/1/')
    rows = [dict(base, id='closed', operation_observation=closed),
            dict(base, id='conflict', operation_observation={**closed, 'status':'conflicting'}),
            dict(base, id='returned', operation_observation=closed, evidence='sample_prices',
                 observed_at='2026-11-16T02:00:00Z', last_price_example=example('2026-11-16T02:00:00Z')),
            dict(base, id='deferred', source='deferred', operation_observation=closed)]
    data = dict(stores=rows, generated_at=stamp, note='test', inventory_complete=False,
                catalog_complete=False, coverage_percent=None,
                coverage_goal={'exclude_reported_closed':True, 'deferred_sources':{'deferred':'Отложенная'}})
    (tmp_path/'coverage-home-3km.json').write_text(json.dumps(data))
    monkeypatch.setattr(coverage, 'Path', lambda _:tmp_path/'coverage.py')
    result = coverage.coverage_inventory(observations={})
    progress = result['mandatory_progress']
    assert result['audit_progress']['unique_known_branches'] == 4
    assert len(result['stores']) == 4
    assert progress['known_branches'] == 2
    assert progress['with_dated_price_examples'] == progress['without_price_examples'] == 1
    assert progress['closed_branches_excluded'] == progress['deferred_branches'] == 1
    assert result['next_steps'][0]['without_price_example_points'] == 1
    assert {r['id'] for r in result['stores'] if r.get('goal_excluded_closed')} == {'closed','deferred'}


def test_excluded_channel_and_deferred_network_are_separate_from_mandatory_coverage(tmp_path, monkeypatch):
    direct='2026-11-16T01:00:00Z'
    delivery='2026-11-17T01:00:00Z'
    allowed={**example(direct), 'sales_channel':'direct', 'price_rub':100}
    old={**example(delivery), 'sales_channel':'yandex_eda', 'price_rub':55}
    base=dict(address='Тестовая улица, 4',latitude=55.8,longitude=37.76,distance_m=0,
              evidence='historical_sample',observed_at=delivery,last_price_example=old)
    rows=[dict(base,source='pyaterochka',id='A'),dict(base,source='pyaterochka',id='B'),
          dict(base,source='pyaterochka',id='C',last_prices_by_channel={'direct':allowed,'yandex_eda':old}),
          dict(base,source='dobryninsky',id='D',last_price_example=allowed,observed_at=direct),
          dict(base,source='yarche_online',id='E',last_price_example=None),
          dict(base,source='okey',id='F',last_price_example=None)]
    data=dict(stores=rows,latitude=55.8,longitude=37.76,radius_m=1000, note='',generated_at=delivery)
    path=tmp_path/'coverage-home-3km.json'
    path.write_text(json.dumps(data))
    monkeypatch.setattr(coverage,'Path',lambda _:tmp_path/'coverage.py')
    journal={'branches':{'a':{'source':'pyaterochka','store_id':'A','store':base,
        'last_price_example':old,'last_prices_by_channel':{'direct':allowed, 'yandex_eda':old},
        'last_catalog_read':{'sales_channel':'yandex_eda','state':'offers','observed_at':delivery}}}}
    result=coverage.coverage_inventory(observations=journal)
    a,b,c,d,e,f=[next(row for row in result['stores'] if row['id']==key) for key in 'ABCDEF']
    for row in (a,c):
        assert row['has_dated_price_example'] and row['last_price_example']['price_rub']==100
        assert row['excluded_sales_channels']==['yandex_eda']
    assert 'last_catalog_read' not in a
    assert 'last_price_example' not in b and not b['has_dated_price_example'] and b['price_gap']
    assert 'yandex_eda' not in c['last_prices_by_channel']
    assert d['has_dated_price_example'] and d['policy']['connection_deferred'] and d['policy']['search_allowed']
    assert e['policy']['coverage_scope']=='closed' and f['policy']['coverage_scope']=='redirected'
    assert result['audit_progress']['unique_known_branches']==6
    assert result['mandatory_progress']['known_branches']==3
    assert result['mandatory_progress']['with_dated_price_examples']==2
    assert result['scope_exclusions']['branches_with_excluded_channel_evidence']==3
    assert json.loads(path.read_text())==data and journal['branches']['a']['last_price_example']==old
