import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI

from grocery.budget import consume
from grocery.catalog_generations import CatalogGenerations
from grocery.catalog_progress import CatalogProgress
from grocery.coverage_journal import CoverageJournal
from grocery.deep_catalog import CatalogSnapshots
from grocery.magnit_photo_cache import MagnitPhotoCache
from grocery.magnit_scan import SORT, native_nutrition_observation
from grocery.models import Store, now
from grocery.promotion_scan import install
from tests.test_product_media import png


STORE = Store(id='500', name='Магнит', address='Москва, Тестовая улица, 9',
              latitude=55.8, longitude=37.75, distance_m=0)
EGGS = {'id': 64047, 'title': 'Яйца'}
MILK = {'id': 64048, 'title': 'Молоко'}
DAIRY = {'id': 63963, 'title': 'Молочный прилавок'}
SCOPE = 'published_product_category'
FIRST_SKU = '1001'
CONDITIONAL_SKU = '1041'
BODY = {'source': 'magnit', 'store_ids': [STORE.id], 'record_snapshot': True, 'max_pages': 1,
        'snapshot_category_id': EGGS['id'], 'max_requests': 10, 'budget_seconds': 25,
        'location': {'source': 'test', 'address': STORE.address, 'latitude': STORE.latitude,
                     'longitude': STORE.longitude, 'radius_m': 100}}


class MagnitCategoryAPI:
    def __init__(self, *, bad_tail=None, short_suffix=None):
        self.bad_tail = bad_tail
        self.short_suffix = short_suffix
        self.short_requests = []
        self.resumed = False
        self.pages = []
        self.add_child = False
        self.rename_milk = False

    async def read(self, url, *, method='GET', params=None, json=None, **kwargs):
        consume()
        assert urlsplit(url).hostname == 'magnit.ru'
        path = urlsplit(url).path
        if path == '/webgate/v1/stores-facade/search/detail':
            assert method == 'POST'
            return {'items': [{'externalId': {'storeCode': STORE.id}, 'storeTypeV2': 'MM', 'address': STORE.address,
                               'coordinates': {'latitude': STORE.latitude, 'longitude': STORE.longitude}}]}
        if path == f'/webgate/v3/categories/store/{STORE.id}':
            assert method == 'GET' and params == {'storetype': '1', 'catalogtype': '1'}
            eggs = {'id': EGGS['id'], 'name': EGGS['title'], 'seoCode': 'yaytsa', 'catalogType': '1'}
            if self.add_child:
                eggs['children'] = [{'id': 64049, 'name': 'Куриные яйца', 'catalogType': '1'}]
            milk_title = 'Молоко питьевое' if self.rename_milk else MILK['title']
            return {'items': [{'id': DAIRY['id'], 'name': DAIRY['title'], 'seoCode': 'molochnyy-prilavok',
                               'catalogType': '1', 'children': [
                                   eggs,
                                   {'id': MILK['id'], 'name': milk_title, 'seoCode': 'moloko', 'catalogType': '1'},
                               ]}]}
        if path == f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}':
            assert method == 'GET' and params == {'storetype': '1', 'catalogtype': '1'}
            return {'id': FIRST_SKU, 'name': f'Яйца {FIRST_SKU} 10 шт', 'storeCode': STORE.id, 'categories': [115651],
                    'pageUrl': f'https://magnit.ru/product/{FIRST_SKU}?shopCode={STORE.id}&shopType=1&catalogType=1'}
        assert path == '/webgate/v2/goods/search' and method == 'POST'
        assert json['categories'] == [EGGS['id']]
        assert json['storeCode'] == STORE.id and json['storeType'] == '1' and json['catalogType'] == '1'
        assert json['sort'] == SORT and not json.get('term')
        page = json['pagination']
        if self.short_suffix is not None:
            return self.short_page(page)
        offset = page['offset']
        assert offset in (0, 40) and page['limit'] == 40
        self.pages.append(offset)
        branch = '999' if offset and self.bad_tail == 'foreign-branch' else STORE.id
        category = MILK if offset and self.bad_tail == 'foreign-echo' else EGGS
        price = 99999 if self.resumed and offset == 0 else 12000
        items = [{'id': str(sku), 'name': f'Яйца {sku} 10 шт', 'price': price, 'quantity': 3,
                  'storeCode': branch, 'catalogType': '1'}
                 for sku in range(1001 + offset, 1001 + min(41, offset + 40))]
        if offset == 0:
            image = 'updated' if self.resumed else 'original'
            items[0]['gallery'] = [{'type': 'IMAGE', 'url': f'https://images-foodtech.magnit.ru/fixture/{image}.webp'}]
            replay = {2: 'changed-resume-variant', 3: 'changed-head-variant'}.get(self.pages.count(0))
            if replay is not None and self.bad_tail == replay:
                items[0]['name'] = f'Яйца {FIRST_SKU} 20 шт'
        if offset == 40:
            items[0].update(price=8999, weighted={'isWeighted': False}, promotion={'isPromotion': True},
                            badges=[{'text': 'от 2 шт по карте'}])
        return {'category': category, 'offerCategoryIds': [115651], 'pagination': {
                    **page, 'hasMore': offset == 0, 'nextOffset': 40 if offset == 0 else None, 'totalCount': 41},
                'items': items}

    def short_page(self, page):
        window = page['offset'], page['limit']
        self.short_requests.append(window)
        assert window in {(0, 40), (0, 1), (1, 4)}
        items = [{'id': str(sku), 'name': f'Яйца {sku} 10 шт', 'price': 12000, 'quantity': 3,
                  'storeCode': STORE.id, 'catalogType': '1'} for sku in range(1002, 1006)]
        if window == (0, 1):
            items = []
        if window == (1, 4):
            if self.short_suffix == 'reordered':
                items.reverse()
            elif self.short_suffix == 'foreign-branch':
                items[-1]['storeCode'] = '999'
        return {'category': EGGS, 'pagination': {
                    **page, 'hasMore': False, 'nextOffset': None, 'totalCount': 0 if window == (0, 1) else 5},
                'items': items}


@asynccontextmanager
async def scan_client(runtime, upstream, *, http=None):
    transport = SimpleNamespace(runtime=runtime, json=upstream.read, http=http, magnit_photo_cache=MagnitPhotoCache())
    engine = SimpleNamespace(transport=transport, search_lock=asyncio.Lock())
    app = FastAPI()
    jobs = install(app, engine)
    try:
        async with httpx.AsyncClient(base_url='http://test', transport=httpx.ASGITransport(app=app)) as client:
            yield client
    finally:
        await jobs.close()


async def submit_snapshot(client, body):
    async def submit():
        result = (await client.post('/api/promotion-scan-jobs/start', json=body)).raise_for_status().json()
        while result['status'] == 'running':
            result = (await client.get(f"/api/promotion-scan-jobs/{result['job_id']}")).raise_for_status().json()
        return result

    return await asyncio.wait_for(submit(), timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize('has_ordinary_quote', [True, False])
async def test_magnit_snapshot_journal_only_uses_new_ordinary_listing_quotes(tmp_path, has_ordinary_quote):
    class Publisher(MagnitCategoryAPI):
        async def read(self, url, *, json=None, **options):
            data = await super().read(url, json=json, **options)
            if urlsplit(url).path == '/webgate/v2/goods/search' and json['pagination']['offset'] == 0:
                card, bundle, unidentified, promotion, ordinary, *other = data['items']
                card.update(price=6900, badges=[{'text': 'Цена по карте'}])
                bundle.update(price=4900, badges=[{'text': 'Цена от 2 шт'}])
                unidentified.update(price=3900, name=unidentified['name'] + ' в ассортименте')
                promotion.update(price=2900, promotion={'isPromotion': True})
                ordinary['isMissing'] = not has_ordinary_quote
                if not self.resumed:
                    ordinary['price'] = 12345
                for row in other:
                    row['isMissing'] = True
            return data

    upstream = Publisher()
    journal = CoverageJournal(tmp_path)
    key = f'magnit:{STORE.id}'
    ledger = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
    async with scan_client(tmp_path, upstream) as client:
        initial = (await submit_snapshot(client, BODY))['snapshot']
        assert initial['next_unread_offset'] == 40
        assert not initial['category_listing']['declared_count_matched']
        sample = journal.data['branches'].get(key, {}).get('last_price_example')
        if has_ordinary_quote:
            assert sample is not None
            assert sample['id'] == '1005' and sample['price_rub'] == 123.45
            assert sample['sales_channel'] == 'magnit_in_store' and sample['price_scope'] == 'branch_catalog'
            assert sample['price_context_method'] == 'native_store_listing'
            accepted, _ = ledger.latest_listing(initial['id'], sample['id'])
            assert sample['observed_at'] == accepted['observed_at']
        else:
            assert sample is None

        upstream.resumed = True
        resume = {**BODY, 'snapshot_id':initial['id'], 'page_offset':40}
        await submit_snapshot(client, resume)
        assert upstream.pages == [0, 0, 40, 0]
        assert journal.data['branches'].get(key, {}).get('last_price_example') == sample

        await submit_snapshot(client, resume)
        assert upstream.pages == [0, 0, 40, 0]
        assert journal.data['branches'].get(key, {}).get('last_price_example') == sample


@pytest.mark.asyncio
async def test_magnit_tree_coverage_excludes_an_older_menu_even_when_the_selected_category_is_unchanged(tmp_path):
    upstream = MagnitCategoryAPI()
    endpoint = f'/api/catalog-tree-coverage/magnit/{STORE.id}'
    async with scan_client(tmp_path, upstream) as client:
        assert (await client.get(endpoint)).status_code == 404
        initial = (await submit_snapshot(client, BODY))['snapshot']
        assert initial['menu_observed_at'] == initial['menu_first_observed_at']

    async with scan_client(tmp_path, upstream) as client:
        before = (await client.get(endpoint)).raise_for_status().json()
        assert before['menu_sha256'] == initial['menu_sha256']
        assert before['menu_observed_at'] == initial['menu_observed_at']
        assert before['category_counts'] == {'total':3,'read':1,'declared_count_matched':0,'partial':1,'not_read':2}
        eggs = next(row for row in before['categories'] if row['id'] == EGGS['id'])
        assert eggs['snapshot_id'] == initial['id'] and eggs['state'] == 'partial'
        assert eggs['source_expected_count'] == 41 and eggs['observed_unique_skus'] == 40
        assert before['observed_unique_skus'] == 40 and before['independent_assortment_total'] is None
        assert before['full_assortment_verified'] is False
        assert (await client.get('/api/catalog-tree-coverage/magnit/999')).status_code == 404

        for renamed in (True, False):
            upstream.rename_milk = renamed
            changed = await submit_snapshot(client, {**BODY, 'snapshot_id':initial['id'],'page_offset':40})
            assert changed['status'] == 'error' and changed['stop_reason'] == 'snapshot_menu_epoch_changed'
            assert upstream.pages == [0]
            current = (await client.get(endpoint)).raise_for_status().json()
            assert (current['menu_sha256'] == initial['menu_sha256']) is not renamed
            assert current['menu_first_observed_at'] != initial['menu_first_observed_at']
            assert current['category_counts']['read'] == 0
            assert all(row['state'] == 'not_read' for row in current['categories'])

        old = (await client.get(f"/api/catalog-snapshots/{initial['id']}")).raise_for_status().json()
        assert old['menu_sha256'] == initial['menu_sha256'] and old['unique_skus'] == 40
        fresh = await submit_snapshot(client, {**BODY, 'max_pages':2})
        assert fresh['stop_reason'] is None
        assert fresh['snapshot']['category_listing']['declared_count_matched']
        assert fresh['snapshot']['id'] != initial['id']
        assert upstream.pages.count(40) == 1


def native_label(*parameters):
    return {'type': 'nutritionFactsType', 'name': 'Пищевая ценность в 100 граммах',
            'parameters': [{'name': name, 'value': value} for name, value in parameters]}


@pytest.mark.parametrize('details, state', [
    (None, 'not_published'),
    ([{'type': 'compositionType'}], 'not_published'),
    ({'type': 'nutritionFactsType'}, 'unreadable'),
    ([native_label()], 'unreadable'),
    ([native_label(('Жиры', None))], 'unreadable'),
    ([native_label(('Жиры', 0))], 'partial'),
    ([native_label(('Ккал', 70), ('Белки', 8), ('Жиры', 0), ('Углеводы', 3))], 'complete'),
    ([native_label(('Ккал', '4'), ('Белки', '3'), ('Жиры', '3.2'))], 'conflicting'),
    ([native_label(('Белки', 1), ('Белки', 2))], 'conflicting'),
    ([native_label(('Жиры', '0,5–1,5 г'))], 'conflicting'),
    ([native_label(('Жиры', '0,5–1,5 г')) | {'name': 'Пищевая ценность'}], 'unreadable'),
    ([native_label(('Жиры', 1)), native_label(('Жиры', 2))], 'conflicting'),
    ([native_label(('Жиры', 0), ('Упаковка', '1–2 кг'))], 'partial'),
])
def test_native_magnit_label_distinguishes_publication_states(details, state):
    observation = native_nutrition_observation(details)
    assert observation['native_nutrition_state'] == state
    assert observation.get('nutrition_blocks_conflict', False) is (state == 'conflicting')
    if state in {'partial', 'complete'}:
        assert observation['nutrition']['fat'] == 0
    else:
        assert 'nutrition' not in observation


@pytest.mark.asyncio
async def test_magnit_nutrition_diagnostics_keep_exact_evidence_dates_and_conflicts(tmp_path):
    detail_path = f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}'
    full_label = native_label(('Ккал', 70), ('Белки', 8), ('Жиры', 0), ('Углеводы', 3))

    class WithNutrition(MagnitCategoryAPI):
        details = [full_label]
        calls = 0
        variant_changed = False

        async def read(self, url, **kwargs):
            data = await super().read(url, **kwargs)
            if urlsplit(url).path == detail_path:
                self.calls += 1
                data['details'] = self.details
                if self.variant_changed:
                    data['name'] += ' другие'
            return data

    upstream = WithNutrition()
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    async with scan_client(tmp_path, upstream) as client:
        snapshot_id = (await submit_snapshot(client, BODY))['snapshot']['id']
        url = f'/api/catalog-snapshots/{snapshot_id}'
        listing = ledger.page(snapshot_id, 0)
        stamp = now()
        _, row = ledger.latest_listing(snapshot_id, FIRST_SKU)
        ledger.record_detail(snapshot_id, FIRST_SKU, {'state': 'verified', 'verified_name': row['name']}, stamp)
        trace = (await client.get(url, params={'sku': FIRST_SKU})).raise_for_status().json()
        assert trace['detail_observation']['native_nutrition_check'] == {'state': 'unknown'}
        assert (await client.get(url)).json()['native_nutrition_checks']['unknown'] == 40

        retry = {**BODY, 'snapshot_id': snapshot_id, 'snapshot_retry_details': True,
                 'snapshot_detail_limit': 1, 'snapshot_verify_photos': True}
        for state, details, coverage in [('complete', [full_label], 1), ('not_published', [], 1),
                                         ('conflicting', [native_label(('Ккал', '4'), ('Белки', '3'), ('Жиры', '3.2'))], 0)]:
            upstream.details = details
            manifest = (await submit_snapshot(client, retry))['snapshot']
            trace = (await client.get(url, params={'sku': FIRST_SKU})).raise_for_status().json()
            recorded = trace['detail_observation']
            check = recorded['native_nutrition_check']
            assert check['state'] == state and check['observed_at'] > stamp
            assert manifest['native_nutrition_checks'][state] == 1
            assert manifest['native_nutrition_checks']['unknown'] == 39
            assert manifest['field_coverage']['nutrition']['confirmed'] == coverage
            if state == 'complete':
                label_stamp = check['observed_at']
            elif state == 'conflicting':
                assert trace['nutrition_evidence']['state'] == 'conflicting'
                assert recorded['last_conflicts']['nutrition_blocks']['observed_at'] == check['observed_at']
            assert recorded['nutrition']['fat'] == 0
            assert recorded['nutrition_observed_at'] == label_stamp
            stamp = check['observed_at']

        upstream.variant_changed = True
        await submit_snapshot(client, retry)
        trace = (await client.get(url, params={'sku': FIRST_SKU})).raise_for_status().json()
        assert trace['detail_observation']['native_nutrition_check'] == {'state': 'unknown'}
        assert ledger.details(snapshot_id, FIRST_SKU)[FIRST_SKU]['native_nutrition_check']['observed_at'] == stamp

    assert upstream.calls == 4
    assert ledger.page(snapshot_id, 0) == listing


@pytest.mark.asyncio
@pytest.mark.parametrize('verify_photos', [True, False], ids=['verify-photo', 'default-without-photo-read'])
async def test_magnit_photo_coverage_requires_opt_in_and_verified_exact_variant(tmp_path, monkeypatch, verify_photos):
    url = 'https://images-foodtech.magnit.ru/fixture/1001.webp'
    detail_path = f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}'

    class WithDetailPhoto(MagnitCategoryAPI):
        async def read(self, request_url, **kwargs):
            data = await super().read(request_url, **kwargs)
            if urlsplit(request_url).path == detail_path:
                data['gallery'] = [{'type': 'IMAGE', 'url': 'https://example.test/other.webp'},
                                   {'type': 'IMAGE', 'url': url}]
            return data

    http = SimpleNamespace()
    photo_checks = []

    async def verify(client, source, requested_url):
        assert client is http and source == 'magnit' and requested_url == url
        proof = {'state': 'working', 'url': url, 'mime': 'image/webp', 'sha256': 'a' * 64, 'checked_at': now()}
        photo_checks.append(proof)
        return proof

    monkeypatch.setattr('grocery.magnit_scan.verify_photo', verify)
    upstream = WithDetailPhoto()
    async with scan_client(tmp_path, upstream, http=http) as client:
        if verify_photos:
            invalid = await client.post('/api/promotion-scan-jobs/start', json={**BODY, 'snapshot_verify_photos': True})
            assert invalid.status_code == 422 and not upstream.pages
        initial = await submit_snapshot(client, BODY)
        sid = initial['snapshot']['id']
        request = {**BODY, 'snapshot_id': sid, 'snapshot_detail_limit': 1}
        if verify_photos:
            request['snapshot_verify_photos'] = True
        enriched = await submit_snapshot(client, request)
        assert enriched.get('stop_reason') is None and enriched.get('details_attempted') == 1, enriched
        trace = (await client.get(f'/api/catalog-snapshots/{sid}', params={'sku': FIRST_SKU})).raise_for_status().json()
        manifest = (await client.get(f'/api/catalog-snapshots/{sid}')).raise_for_status().json()

    detail = trace['detail_observation']
    assert detail['verified_name'] == f'Яйца {FIRST_SKU} 10 шт'
    if verify_photos:
        proof, = photo_checks
        assert detail['photo_observation'] == proof
    else:
        assert photo_checks == [] and detail.get('photo_observation') is None
    fields = manifest['field_coverage']
    assert fields['exact_name'] == {'confirmed': 1, 'total': 40}
    assert fields['working_photo'] == {'confirmed': int(verify_photos), 'total': 40}
    assert fields['nutrition']['confirmed'] == fields['complete_card']['confirmed'] == 0


@pytest.mark.asyncio
async def test_magnit_snapshot_keeps_assortment_rows_without_counting_exact_fields(tmp_path, monkeypatch):
    exact_sku = '1003'
    nutrition = {'basis':'100g','kcal':172,'protein':12.8,'fat':13.1,'carbs':0.5}
    label = {'type':'nutritionFactsType','name':'Пищевая ценность в 100 граммах','parameters':[
        {'name':'Ккал','value':172}, {'name':'Белки','value':12.8},
        {'name':'Жиры','value':13.1}, {'name':'Углеводы','value':0.5}]}
    photo_url = 'https://images-foodtech.magnit.ru/fixture/eggs.webp'
    card_requests, photo_requests = [], []

    class MixedVariants(MagnitCategoryAPI):
        async def read(self, url, **kwargs):
            path = urlsplit(url).path
            if path.startswith('/webgate/v2/goods/') and '/stores/' in path:
                consume()
                sku = path.split('/')[-3]
                card_requests.append(sku)
                assert sku == exact_sku
                return {'id':sku,'name':f'Яйца {sku} 10 шт','storeCode':STORE.id,'categories':[115651],
                        'pageUrl':f'https://magnit.ru/product/{sku}?shopCode={STORE.id}&shopType=1&catalogType=1',
                        'details':[label], 'gallery':[{'type':'IMAGE','url':photo_url}]}
            result = await super().read(url, **kwargs)
            if path == '/webgate/v2/goods/search':
                for row in result['items'][:2]:
                    row['name'] += ' в ассортименте'
                    row['details'] = [label]
            return result

    async def verify(client, source, requested_url):
        photo_requests.append(requested_url)
        return {'state':'working','url':requested_url,'mime':'image/webp','sha256':'b'*64,'checked_at':now()}

    monkeypatch.setattr('grocery.magnit_scan.verify_photo', verify)
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    async with scan_client(tmp_path, MixedVariants(), http=SimpleNamespace()) as client:
        sid = (await submit_snapshot(client, BODY))['snapshot']['id']
        listing = ledger.page(sid,0)
        published_page, published_row = ledger.latest_listing(sid,FIRST_SKU)
        stamp = now()
        legacy_name = listing['rows'][0]['name']
        ledger.record_detail(sid,FIRST_SKU,{'state':'verified','verified_name':legacy_name,'nutrition':nutrition,
            'native_nutrition_state':'complete',
            'photo_observation':{'state':'working','url':photo_url,'mime':'image/webp','sha256':'a'*64,
                                 'checked_at':stamp}},stamp)
        saved = ledger.details(sid,FIRST_SKU)
        candidates = ledger.detail_candidates(sid,verify_photos=True)
        assert FIRST_SKU not in candidates and '1002' not in candidates
        assert next(iter(candidates)) == exact_sku
        url = f'/api/catalog-snapshots/{sid}'
        report = (await client.get(url)).raise_for_status().json()
        trace = (await client.get(url, params={'sku':FIRST_SKU})).raise_for_status().json()
        run = {**BODY,'snapshot_id':sid}
        gallery = await submit_snapshot(client,{**run,'snapshot_gallery_photo':{'sku':FIRST_SKU,'position':1}})
        enriched = await submit_snapshot(client,{**run,'snapshot_detail_limit':1,'snapshot_verify_photos':True})

    assert trace['variant_state'] == 'assortment_unspecified' and trace['name'] == legacy_name
    assert trace['freshness']['price']['observed_at'] == published_page['observed_at']
    assert trace['freshness']['stock']['observed_at'] == published_row['stock_observed_at']
    for field in ('verified_name','nutrition','native_nutrition_check','photo_observation'):
        assert field not in trace['detail_observation']
    assert gallery['stop_reason'] == 'gallery_sku_not_eligible_in_snapshot'
    assert card_requests == [exact_sku] and photo_requests == [photo_url]
    assert enriched['details_attempted'] == 1
    assert report['detail_observations']['unresolved_assortment_skus'] == 2
    assert enriched['snapshot']['detail_observations']['unresolved_assortment_skus'] == 2
    assert report['native_nutrition_checks']['complete'] == 0
    assert sum(report['native_nutrition_checks'].values()) == 38
    for key in ('exact_name','working_photo','nutrition','complete_card'):
        assert report['field_coverage'][key]['confirmed'] == 0
        assert enriched['snapshot']['field_coverage'][key]['confirmed'] == 1
    for key in ('assortment','price','availability'):
        assert report['field_coverage'][key]['confirmed'] == 40
        assert enriched['snapshot']['field_coverage'][key] == report['field_coverage'][key]
    assert ledger.details(sid,FIRST_SKU) == saved and ledger.page(sid,0) == listing


@pytest.mark.asyncio
async def test_magnit_manufacturer_notice_withholds_exact_fields_but_keeps_price(tmp_path):
    detail_path = f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}'
    title = f'Яйца {FIRST_SKU} 10 шт'
    photo_url = 'https://images-foodtech.magnit.ru/fixture/original.webp'

    class Upstream(MagnitCategoryAPI):
        async def read(self, url, **kwargs):
            data = await super().read(url, **kwargs)
            path = urlsplit(url).path
            if path == '/webgate/v2/goods/search':
                data['items'] = data['items'][:1]
                data['pagination'].update(totalCount=1, hasMore=False, nextOffset=None)
            if path == detail_path:
                data.update(quantity=4, gallery=[{'type':'IMAGE','url':photo_url}], details=[
                    {'type':'stringType','name':'Дополнительная информация',
                     'value':'Характеристики могут отличаться — его поставляют разные производители.'},
                ])
            return data

    async with scan_client(tmp_path, Upstream()) as client:
        first = (await submit_snapshot(client, BODY))['snapshot']
        sid = first['id']
        ledger = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
        observed_at = now()
        photo = {'url':photo_url,'mime':'image/webp','state':'working','sha256':'a'*64,
                 'checked_at':observed_at}
        ledger.record_detail(sid, FIRST_SKU, {'state':'verified','verified_name':title,
            'photo_gallery':{'urls':[photo_url],'observed_at':observed_at},'photo_observation':photo}, observed_at)
        label = {'basis':'100g','kcal':130,'protein':10,'fat':9,'carbs':1}
        assert ledger.record_package_label(sid, FIRST_SKU, photo['sha256'], name=title,
                                           package_amount=10, package_unit='piece', gtin='4600000000008', nutrition=label)
        original = ledger.pages(sid)
        assert ledger.manifest(sid)['nutrition_evidence']['confirmed'] == 1
        result = await submit_snapshot(client, {**BODY, 'snapshot_id':sid,'snapshot_detail_limit':1,
                                                 'snapshot_retry_details':True})
        assert result['details_attempted'] == 1
        trace = (await client.get('/api/catalog-snapshots/'+sid,params={'sku':FIRST_SKU})).raise_for_status().json()
        assert trace['variant_state'] == 'manufacturer_unspecified' and trace['state'] == 'comparable_price'
        assert trace['exact_photo_evidence']['state'] == trace['nutrition_evidence']['state'] == 'unknown'
        assert 'pictured_package_nutrition' not in trace
        assert trace['detail_observation']['manufacturer_variation_observed_at']
        assert ledger.package_labels(sid, FIRST_SKU)[FIRST_SKU]
        assert ledger.pages(sid) == original
        report = (await client.get('/api/catalog-tree-coverage/magnit/'+STORE.id)).raise_for_status().json()
        assert report['observed_unique_skus'] == report['unknown_variant_skus'] == 1
        assert report['observed_unique_variants'] == 0
        category = next(row for row in report['categories'] if row['id']==EGGS['id'])
        assert category['manufacturer_unspecified_skus'] == 1
        assert category['field_coverage']['price']['confirmed'] == 1
        assert category['field_coverage']['working_photo']['confirmed'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('condition, unit_minor, total_price, assorted, requires_loyalty', [
    ('1 + 1 по карте', 501, 10.01, False, True),
    ('от 2 шт по карте', 3999, 79.98, False, True),
    ('от 2 шт по карте', 3999, 79.98, True, True),
    ('Скидка от 2 шт', 4200, 84.00, False, None),
])
async def test_magnit_snapshot_uses_exact_card_terms_for_conditional_price(tmp_path, condition, unit_minor,
                                                                      total_price, assorted, requires_loyalty):
    detail_path = f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}'
    title = f'Яйца {FIRST_SKU} 10 шт' + (' в ассортименте' if assorted else '')
    end = datetime.now(timezone.utc) + timedelta(days=1)

    class Upstream(MagnitCategoryAPI):
        matching = True
        promotion = True

        async def read(self, url, **kwargs):
            data = await super().read(url, **kwargs)
            path = urlsplit(url).path
            if path == '/webgate/v2/goods/search':
                data['items'] = data['items'][:1]
                data['pagination'].update(totalCount=1, hasMore=False, nextOffset=None)
                data['items'][0].update(name=title, price=unit_minor, weighted={'isWeighted': False},
                                        promotion={'isPromotion': True}, badges=[{'text': condition}])
            if path == detail_path:
                data['name'] = title
                data['details'] = [{'type': 'nutritionFactsType', 'name': 'Пищевая ценность в 100 граммах',
                                    'parameters': [{'name': name, 'value': value} for name, value in (
                                        ('ккал', 125), ('Белки', 10), ('Жиры', 8), ('Углеводы', 0))]}]
                if self.promotion:
                    badge = {'text': condition}
                    old_price = 1001 if condition.startswith('1 + 1') else 5299
                    if requires_loyalty:
                        badge['description'] = (
                            'Купите два товара сразу. Если покажете карту Магнит Плюс, получите скидку. '
                            'Иначе цена станет доакционной. Только в магазинах Магнит. '
                            'Не распространяется на доставку или самовывоз.')
                    data.update(price=unit_minor, quantity=3, weighted={'isWeighted': False},
                                promotion={'isPromotion': True, 'oldPrice': old_price, 'endDate': end.isoformat()},
                                badges=[badge])
                if not self.matching:
                    data['name'] = f'Яйца {FIRST_SKU} 20 шт'
            return data

    upstream = Upstream()
    async with scan_client(tmp_path, upstream) as client:
        initial = (await submit_snapshot(client, BODY))['snapshot']
        sid = initial['id']
        ledger = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
        listing = ledger.pages(sid)
        ledger.record_detail(sid, FIRST_SKU, {
            'state': 'verified', 'verified_name': title,
        }, (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
        assert initial['conditional_price_coverage'] == {'confirmed': 0, 'total': 1, 'stale': 0, 'expired': 0}
        request = {**BODY, 'snapshot_id': sid, 'snapshot_detail_limit': 1, 'snapshot_verify_photos': assorted}
        audited = await submit_snapshot(client, request)
        assert audited['details_attempted'] == 1
        manifest_path = f'/api/catalog-snapshots/{sid}'
        manifest = (await client.get(manifest_path)).raise_for_status().json()
        trace = (await client.get(manifest_path, params={'sku': FIRST_SKU})).raise_for_status().json()
        quote_key = 'verified_quantity_price' if requires_loyalty else 'quantity_price_unknown_loyalty'
        quote = trace[quote_key]
        assert quote['source'] == 'magnit_exact_pdp'
        assert quote['condition'] == condition and quote['minimum_quantity'] == 2
        assert quote['requires_loyalty'] is requires_loyalty
        if not requires_loyalty:
            assert 'verified_quantity_price' not in trace
            assert trace['published_quantity_price']['requires_loyalty'] is None
        assert quote['advertised_price_rub'] == unit_minor / 100 and quote['minimum_total_rub'] == total_price
        assert quote['freshness']['state'] == 'fresh'
        assert quote['freshness']['observed_at'] == trace['detail_observation']['conditional_price_checked_at']
        assert trace['state'] == 'no_comparable_price'
        assert manifest['conditional_price_coverage'] == {
            'confirmed': int(bool(requires_loyalty)), 'total': 1, 'stale': 0, 'expired': 0,
        }
        assert manifest['quantity_prices_unknown_loyalty'] == {
            'fresh': int(requires_loyalty is None), 'stale': 0, 'expired': 0,
        }
        assert manifest['field_coverage']['nutrition']['confirmed'] == int(not assorted)
        assert manifest['field_coverage']['price'] == manifest['field_coverage']['complete_card'] == {'confirmed': 0, 'total': 1}
        assert ledger.pages(sid) == listing
        expired = ledger.manifest(sid, clock=end + timedelta(seconds=1))
        assert expired['conditional_price_coverage'] == {
            'confirmed': 0, 'total': 1, 'stale': 0, 'expired': int(bool(requires_loyalty)),
        }
        assert expired['quantity_prices_unknown_loyalty']['expired'] == int(requires_loyalty is None)
        assert (await submit_snapshot(client, request))['details_attempted'] == 0

        upstream.matching = False
        retry = {**request, 'snapshot_retry_details': True}
        assert (await submit_snapshot(client, retry))['details_attempted'] == 1
        changed = (await client.get(manifest_path, params={'sku': FIRST_SKU})).raise_for_status().json()
        assert quote_key not in changed

        upstream.matching = True
        upstream.promotion = False
        assert (await submit_snapshot(client, retry))['details_attempted'] == 1
        withdrawn = (await client.get(manifest_path, params={'sku': FIRST_SKU})).raise_for_status().json()
        assert quote_key not in withdrawn
        assert 'conditional_price_observation' not in withdrawn['detail_observation']
        assert ledger.pages(sid) == listing


@pytest.mark.asyncio
async def test_magnit_quantity_price_audit_reads_only_conditional_cards(tmp_path):
    conditional_sku = '1002'
    condition = 'от 3 шт по карте'
    valid_until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    pdp_reads = []

    class MixedPrices(MagnitCategoryAPI):
        async def read(self, url, *, method='GET', params=None, json=None, **kwargs):
            path = urlsplit(url).path
            if path == f'/webgate/v2/goods/{conditional_sku}/stores/{STORE.id}':
                consume()
                pdp_reads.append(conditional_sku)
                assert method == 'GET' and params == {'storetype': '1', 'catalogtype': '1'}
                return {'id': conditional_sku, 'name': f'Яйца {conditional_sku} 10 шт',
                        'storeCode': STORE.id, 'catalogType': '1', 'price': 6999, 'quantity': 7,
                        'pageUrl': f'https://magnit.ru/product/{conditional_sku}?shopCode={STORE.id}&shopType=1&catalogType=1',
                        'weighted': {'isWeighted': False},
                        'promotion': {'isPromotion': True, 'oldPrice': 12000, 'endDate': valid_until},
                        'badges': [{'text': condition}]}
            data = await super().read(url, method=method, params=params, json=json, **kwargs)
            if path == f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}':
                pdp_reads.append(FIRST_SKU)
            if path == '/webgate/v2/goods/search':
                data['items'] = data['items'][:2]
                data['pagination'].update(totalCount=2, hasMore=False, nextOffset=None)
                data['items'][1].update(price=6999, weighted={'isWeighted': False},
                                        promotion={'isPromotion': True}, badges=[{'text': condition}])
            return data

    upstream = MixedPrices()
    async with scan_client(tmp_path, upstream) as client:
        initial = (await submit_snapshot(client, BODY))['snapshot']
        snapshot_id = initial['id']
        url = f'/api/catalog-snapshots/{snapshot_id}'
        ledger = CatalogSnapshots(tmp_path/'catalog-progress.sqlite3')
        listing = ledger.pages(snapshot_id)
        assert [(row['sku'], row['price_state']) for row in listing[0]['rows']] == [
            (FIRST_SKU, 'priced'), (conditional_sku, 'quantity_required'),
        ]
        assert initial['conditional_price_coverage'] == {'confirmed': 0, 'total': 1, 'stale': 0, 'expired': 0}

        async def trace(sku):
            return (await client.get(url, params={'sku': sku})).raise_for_status().json()

        before_regular = await trace(FIRST_SKU)
        before_conditional = await trace(conditional_sku)
        filtered = {**BODY, 'snapshot_quantity_prices_only': True}
        for malformed in ({**filtered, 'snapshot_id': snapshot_id}, {**filtered, 'snapshot_detail_limit': 2}):
            response = await client.post('/api/promotion-scan-jobs/start', json=malformed)
            assert response.status_code == 422
        assert pdp_reads == []

        request = {**filtered, 'snapshot_id': snapshot_id, 'snapshot_detail_limit': 2}
        audited = await submit_snapshot(client, request)
        assert audited['details_attempted'] == 1 and pdp_reads == [conditional_sku]
        snapshot = audited['snapshot']
        assert snapshot['conditional_price_coverage'] == {'confirmed': 1, 'total': 1, 'stale': 0, 'expired': 0}
        assert snapshot['field_coverage']['price'] == initial['field_coverage']['price'] == {'confirmed': 1, 'total': 2}
        regular = await trace(FIRST_SKU)
        regular_price_time = before_regular['freshness']['price']['observed_at']
        assert regular['state'] == before_regular['state'] == 'comparable_price'
        assert regular['detail_observation'] is before_regular['detail_observation'] is None
        assert regular['freshness']['price']['observed_at'] == regular_price_time
        after = await trace(conditional_sku)
        quote = after['verified_quantity_price']
        assert quote['source'] == 'magnit_exact_pdp' and quote['condition'] == condition
        assert quote['minimum_quantity'] == 3 and quote['requires_loyalty'] is True
        assert quote['advertised_price_rub'] == 69.99 and quote['minimum_total_rub'] == 209.97
        assert quote['valid_until'] == valid_until and quote['freshness']['state'] == 'fresh'
        assert quote['freshness']['observed_at'] == after['detail_observation']['conditional_price_checked_at']
        assert after['state'] == before_conditional['state'] == 'no_comparable_price'
        assert after['freshness']['price'] == before_conditional['freshness']['price']
        assert after['observed_at'] == before_conditional['observed_at']

        assert (await submit_snapshot(client, request))['details_attempted'] == 0
        assert pdp_reads == [conditional_sku]
        ordinary = {**BODY, 'snapshot_id': snapshot_id, 'snapshot_detail_limit': 2}
        assert (await submit_snapshot(client, ordinary))['details_attempted'] == 1
        assert pdp_reads == [conditional_sku, FIRST_SKU]
        assert (await trace(FIRST_SKU))['freshness']['price']['observed_at'] == regular_price_time
        assert (await trace(conditional_sku))['detail_observation'] == after['detail_observation']
        assert ledger.pages(snapshot_id) == listing


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['fresh','legacy','stale','variant-conflict','conflict-during-image'])
async def test_magnit_photo_reuses_only_fresh_exact_gallery_after_reopen(tmp_path,monkeypatch,case):
    photo_url = 'https://images-foodtech.magnit.ru/fixture/1001.png'
    detail_path = f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}'

    class Upstream(MagnitCategoryAPI):
        has_gallery = case != 'legacy'
        variant_changed = False

        def __init__(self):
            super().__init__()
            self.pdp_reads = []

        async def read(self, url, *, method='GET', **kwargs):
            data = await super().read(url,method=method,**kwargs)
            if urlsplit(url).path == detail_path:
                self.pdp_reads.append((method,url))
                if self.has_gallery:
                    data['gallery'] = [{'type':'IMAGE','url':url} for url in (
                        'https://invalid.test/image.png',photo_url,photo_url)]
                data['quantity'] = 7
                data['details'] = [{'type':'nutritionFactsType','name':'Пищевая ценность в 100 граммах',
                    'parameters':[{'name':name,'value':value} for name,value in (
                        ('ккал',125),('Белки',10),('Жиры',8),('Углеводы',0))]}]
                if self.variant_changed:
                    data['name'] = f'Яйца {FIRST_SKU} 20 шт'
            return data

    image_requests = []

    def serve_image(request):
        consume()
        image_requests.append((request.method,str(request.url)))
        if case == 'conflict-during-image':
            ledger.record_detail(sid,FIRST_SKU,{'state':'variant_unverified'},now())
        return httpx.Response(200,headers={'Content-Type':'image/png'},content=png())

    upstream = Upstream()
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_image)) as images:
        async with scan_client(tmp_path,upstream,http=images) as client:
            initial = await submit_snapshot(client,BODY)
            sid = initial['snapshot']['id']
            before_page = ledger.page(sid,0)
            body = {**BODY,'snapshot_id':sid,'snapshot_detail_limit':1}
            with monkeypatch.context() as first_read:
                if case == 'stale':
                    old_stamp = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
                    first_read.setattr('grocery.magnit_scan.now',lambda:old_stamp)
                assert (await submit_snapshot(client,body))['details_attempted'] == 1
            before = ledger.details(sid,FIRST_SKU)[FIRST_SKU]
            assert before['nutrition']['protein'] == 10 and not image_requests
            assert before['stock_observation'] == {
                'availability':'available','observed_at':before['name_observed_at'],'evidence':'magnit_exact_pdp'}
            if case == 'legacy':
                assert 'photo_gallery' not in before
            else:
                assert before['photo_gallery'] == {'urls':[photo_url],'observed_at':before['name_observed_at']}

        if case == 'variant-conflict':
            ledger.record_detail(sid,FIRST_SKU,{'state':'variant_unverified'},now())
            upstream.variant_changed = True
        upstream.has_gallery = True
        async with scan_client(tmp_path,upstream,http=images) as client:
            result = await submit_snapshot(client,{**body,'snapshot_verify_photos':True})
            assert result['details_attempted'] == 1 and result['stop_reason'] is None

    assert len(upstream.pdp_reads) == (1 if case in {'fresh','conflict-during-image'} else 2)
    assert all(method=='GET' for method,_ in upstream.pdp_reads)
    assert image_requests == ([] if case == 'variant-conflict' else [('GET',photo_url)])
    expected_requests = {'fresh':3,'legacy':4,'stale':4,'variant-conflict':3,'conflict-during-image':3}
    assert result['request_budget']['used'] == expected_requests[case]
    assert ledger.page(sid,0) == before_page
    after = ledger.details(sid,FIRST_SKU)[FIRST_SKU]
    has_conflict = case in {'variant-conflict','conflict-during-image'}
    assert result['snapshot']['field_coverage']['working_photo']['confirmed'] == int(not has_conflict)
    if case == 'fresh':
        assert after == before | {'photo_observation':after['photo_observation']}
    if has_conflict:
        assert after['last_attempt_state'] == 'variant_unverified'
        assert after['photo_gallery'] == before['photo_gallery']
    if case == 'conflict-during-image':
        assert 'photo_observation' not in after


@pytest.mark.asyncio
@pytest.mark.parametrize('second_card', ['matches', 'wrong_branch', 'recovered_variant'])
async def test_magnit_shares_validated_photo_only_after_second_exact_pdp(tmp_path, second_card):
    photo_url = 'https://images-foodtech.magnit.ru/fixture/shared.png'
    second_id = '501'
    card_reads = []
    image_reads = []

    class TwoBranches(MagnitCategoryAPI):
        async def read(self, url, *, method='GET', params=None, json=None, **kwargs):
            path = urlsplit(url).path
            if path == '/webgate/v1/stores-facade/search/detail':
                data = await super().read(url, method=method, params=params, json=json, **kwargs)
                data['items'].append({**data['items'][0], 'externalId': {'storeCode': second_id},
                                      'storeTypeV2': 'ZARYAD', 'address': 'Москва, Тестовая улица, 11'})
                return data
            if path.startswith('/webgate/v3/categories/store/'):
                assert path.rsplit('/',1)[1] in {STORE.id, second_id}
                first_path = f'https://magnit.ru/webgate/v3/categories/store/{STORE.id}'
                return await super().read(first_path,
                                          method=method, params={'storetype': '1', 'catalogtype': '1'}, **kwargs)
            if path == '/webgate/v2/goods/search':
                selected = json['storeCode']
                data = await super().read(url, method=method, json={**json, 'storeCode': STORE.id, 'storeType': '1'}, **kwargs)
                price = 12000 if selected == STORE.id else 15000
                data['items'] = [{**data['items'][0], 'storeCode': selected, 'price': price}]
                data['pagination'].update(totalCount=1, hasMore=False, nextOffset=None)
                return data
            consume()
            selected = path.rsplit('/',1)[1]
            assert path == f'/webgate/v2/goods/{FIRST_SKU}/stores/{selected}'
            assert selected in {STORE.id, second_id}
            store_type = '1' if selected == STORE.id else '16'
            assert method == 'GET' and params == {'storetype': store_type, 'catalogtype': '1'}
            card_reads.append(selected)
            echoed = selected if selected == STORE.id or second_card != 'wrong_branch' else '999'
            return {'id': FIRST_SKU, 'name': f'Яйца {FIRST_SKU} 10 шт', 'storeCode': echoed,
                    'pageUrl': f'https://magnit.ru/product/{FIRST_SKU}?shopCode={echoed}&shopType={store_type}&catalogType=1',
                    'gallery': [{'type': 'IMAGE', 'url': photo_url}], 'quantity': 7 if selected == STORE.id else 0,
                    'details': [native_label(('Ккал', 70), ('Белки', 8 if selected == STORE.id else 9),
                                             ('Жиры', 0), ('Углеводы', 3))]}

    def serve_image(request):
        consume()
        image_reads.append(str(request.url))
        return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=png())

    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_image)) as images:
        async with scan_client(tmp_path, TwoBranches(), http=images) as client:
            results = []
            for store in (STORE.id, second_id):
                body = {**BODY, 'store_ids': [store]}
                ident = (await submit_snapshot(client, body))['snapshot']['id']
                before = ledger.page(ident, 0)
                if store == second_id and second_card == 'recovered_variant':
                    ledger.record_detail(ident,FIRST_SKU,{'state':'variant_unverified'},now())
                result = await submit_snapshot(client, {**body, 'snapshot_id': ident, 'snapshot_detail_limit': 1,
                                                        'snapshot_verify_photos': True})
                assert ledger.page(ident, 0) == before
                results.append((result, ledger.details(ident, FIRST_SKU)[FIRST_SKU]))
            assert card_reads == [STORE.id, second_id]
            assert image_reads == [photo_url] * (2 if second_card == 'recovered_variant' else 1)
            if second_card == 'matches':
                gallery = await submit_snapshot(client, {**body, 'snapshot_id': ident,
                    'snapshot_gallery_photo': {'sku': FIRST_SKU, 'position': 1}})
                assert gallery['gallery_photo']['stored']
                assert image_reads == [photo_url, photo_url]

    (first_job, first), (second_job, second) = results
    assert first_job['request_budget']['used'] == 4
    assert second_job['request_budget']['used'] == (4 if second_card == 'recovered_variant' else 3)
    if second_card != 'wrong_branch':
        if second_card == 'matches':
            assert second['photo_observation'] == first['photo_observation']
            assert second['name_observed_at'] > second['photo_observation']['checked_at']
        else:
            assert second['name_observed_at'] <= second['photo_observation']['checked_at']
            assert second['last_conflicts']['identity']['matched_again_at'] == second['name_observed_at']
        assert (first['stock_observation']['availability'], second['stock_observation']['availability']) == ('available','unavailable')
        assert (first['nutrition']['protein'],second['nutrition']['protein']) == (8,9)
    else:
        assert second['last_attempt_state'] == 'context_unverified'
        assert second['photo_observation']['state'] == 'unverified'
        assert second_job['snapshot']['field_coverage']['working_photo']['confirmed'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(('case','first_limit','first_photo_status','initial_stop','resume_url'), [
    ('before-image', 3, 200, 'budget', 'front.png'),
    ('between-angles', 4, 404, 'budget', 'rear.png'),
    ('access-denied', 4, 403, 'HTTP 403', None),
    ('source-unavailable', 4, 503, 'HTTP 503', None),
    ('retry-after', 4, 418, 'Retry-After', None),
    ('single-angle-missing', 4, 404, None, None),
])
async def test_magnit_local_photo_budget_continues_without_rereading_card(
        tmp_path, case, first_limit, first_photo_status, initial_stop, resume_url):
    base = 'https://images-foodtech.magnit.ru/fixture/'
    front, rear = base+'front.png', base+'rear.png'
    gallery = [front] if case == 'single-angle-missing' else [front, rear]
    detail_path = f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}'

    class Upstream(MagnitCategoryAPI):
        card_reads = 0

        async def read(self, url, **kwargs):
            data = await super().read(url, **kwargs)
            path = urlsplit(url).path
            if path.endswith('/goods/search'):
                data['items'] = data['items'][:1]
                data['pagination'].update(totalCount=1, hasMore=False, nextOffset=None)
            if path == detail_path:
                self.card_reads += 1
                data.update(gallery=[{'type':'IMAGE','url':url} for url in gallery],
                            details=[native_label(('Белки',8))], quantity=3)
            return data

    upstream = Upstream()
    photo_requests = []

    def serve_image(request):
        consume()
        url = str(request.url)
        photo_requests.append(url)
        status = first_photo_status if url == front else 200
        headers = {'Content-Type':'image/png'}
        if case == 'retry-after':
            headers['Retry-After'] = '60'
        return httpx.Response(status, headers=headers, content=png())

    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_image)) as images:
        async with scan_client(tmp_path, upstream, http=images) as client:
            snapshot = (await submit_snapshot(client, BODY))['snapshot']
            ident = snapshot['id']
            page = ledger.page(ident, 0)
            job = {**BODY, 'snapshot_id':ident, 'snapshot_detail_limit':1, 'snapshot_verify_photos':True}
            first = await submit_snapshot(client, {**job, 'max_requests':first_limit})
            saved = ledger.details(ident,FIRST_SKU)[FIRST_SKU]
            assert first['stop_reason'] == initial_stop
            assert first['details_attempted'] == 1
            assert first['snapshot']['field_coverage']['exact_name']['confirmed'] == 1
            assert first['snapshot']['field_coverage']['working_photo']['confirmed'] == 0
            assert saved['native_nutrition_check']['state'] == 'partial'
        if resume_url:
            remaining = gallery[gallery.index(base+resume_url):]
            assert saved['photo_observation']['remaining_gallery_urls'] == remaining
        else:
            assert 'remaining_gallery_urls' not in saved['photo_observation']

        async with scan_client(tmp_path, upstream, http=images) as client:
            resumed = await submit_snapshot(client, {**job,'max_requests':3})

    assert upstream.card_reads == 1
    expected_requests = ([] if first_limit == 3 else [front]) + ([base+resume_url] if resume_url else [])
    assert photo_requests == expected_requests
    assert resumed['details_attempted'] == bool(resume_url)
    assert resumed['request_budget']['used'] == (3 if resume_url else 2)
    assert resumed['snapshot']['field_coverage']['working_photo']['confirmed'] == bool(resume_url)
    after = ledger.details(ident,FIRST_SKU)[FIRST_SKU]
    assert {key:value for key,value in saved.items() if key != 'photo_observation'} == {
        key:value for key,value in after.items() if key != 'photo_observation'}
    assert ledger.page(ident, 0) == page
    if resume_url:
        assert after['photo_observation']['url'] == base+resume_url
        assert 'remaining_gallery_urls' not in after['photo_observation']
    else:
        assert saved == after


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['fresh','legacy-gallery','variant-during-image'])
async def test_magnit_targeted_gallery_photo_preserves_primary_and_checks_variant(tmp_path,case):
    base = 'https://images-foodtech.magnit.ru/fixture/'
    urls = [base+name for name in ('front.png','side.png','label.png')]
    detail_path = f'/webgate/v2/goods/{FIRST_SKU}/stores/{STORE.id}'

    class Upstream(MagnitCategoryAPI):
        complete_gallery = case != 'legacy-gallery'
        pdp_reads = 0

        async def read(self, url, *, method='GET', **kwargs):
            data = await super().read(url,method=method,**kwargs)
            if urlsplit(url).path == detail_path:
                self.pdp_reads += 1
                gallery = urls if self.complete_gallery else urls[:2]
                data['gallery'] = [{'type':'IMAGE','url':url} for url in gallery]
            return data

    image_requests = []
    image_label = png(bytes((0,0,0,0)))

    def serve_image(request):
        consume()
        url = str(request.url)
        image_requests.append(url)
        if case == 'variant-during-image' and url==urls[2]:
            ledger.record_detail(sid,FIRST_SKU,{'state':'variant_unverified'},now())
        return httpx.Response(200,headers={'Content-Type':'image/png'},content=image_label if url==urls[2] else png())

    upstream = Upstream()
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_image)) as images:
        async with scan_client(tmp_path,upstream,http=images) as client:
            sid = (await submit_snapshot(client,BODY))['snapshot']['id']
            job = {**BODY,'snapshot_id':sid}
            await submit_snapshot(client,{**job,'snapshot_detail_limit':1,'snapshot_verify_photos':True})
            as_saved = ledger.details(sid,FIRST_SKU)[FIRST_SKU]
            upstream.complete_gallery = True
            result = await submit_snapshot(client,{**job,'snapshot_gallery_photo':{'sku':FIRST_SKU,'position':3}})
            trace = (await client.get(f'/api/catalog-snapshots/{sid}',params={'sku':FIRST_SKU})).raise_for_status().json()
            unknown = await submit_snapshot(client,{**job,'snapshot_gallery_photo':{'sku':'9999','position':1}})
            assert unknown['stop_reason'] == 'gallery_sku_not_eligible_in_snapshot'

    assert upstream.pdp_reads == (2 if case=='legacy-gallery' else 1)
    assert image_requests == [urls[0],urls[2]]
    assert result['request_budget']['used'] == (4 if case=='legacy-gallery' else 3)
    detail = trace['detail_observation']
    assert detail['photo_observation'] == as_saved['photo_observation']
    assert detail['photo_gallery']['urls'] == urls
    observation = result['gallery_photo']
    assert observation['url'] == urls[2] and observation['sha256'] != detail['photo_observation']['sha256']
    if case == 'variant-during-image':
        assert not observation['stored'] and observation['state'] == 'context_changed'
        assert 'photo_gallery_observations' not in detail
    else:
        assert observation['stored'] and observation['state'] == 'working'
        assert detail['photo_gallery_observations'][urls[2]]['sha256'] == observation['sha256']
        assert result['snapshot']['field_coverage']['working_photo']['confirmed'] == 1
    if case == 'fresh':
        assert detail == as_saved | {'photo_gallery_observations':detail['photo_gallery_observations']}


class GalleryBatchAPI(MagnitCategoryAPI):
    branch_path = '/webgate/v1/stores-facade/search/detail'
    menu_path = f'/webgate/v3/categories/store/{STORE.id}'

    def __init__(self):
        super().__init__()
        self.calls = []
        self.galleries = {
            sku:[f'https://images-foodtech.magnit.ru/fixture/{sku}-{angle}.png' for angle in ('front','label')]
            for sku in (FIRST_SKU,'1002')
        }

    async def read(self, url, *, method='GET', params=None, **kwargs):
        path = urlsplit(url).path
        self.calls.append(path)
        if path.startswith('/webgate/v2/goods/') and path.endswith('/stores/'+STORE.id):
            consume()
            sku = path.split('/')[4]
            assert method == 'GET' and params == {'catalogtype':'1','storetype':'1'}
            product = {'id':sku,'name':f'Яйца {sku} 10 шт','storeCode':STORE.id,'catalogType':'1',
                       'pageUrl':f'https://magnit.ru/product/{sku}?shopCode={STORE.id}&shopType=1&catalogType=1',
                       'quantity':3,'details':[native_label(('Жиры',3),('Белки',8))]}
            if sku in self.galleries:
                product['gallery'] = [{'type':'IMAGE','url':url} for url in self.galleries[sku]]
            return product
        return await super().read(url,method=method,params=params,**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(('first_status','first_result'), [(200,'working'),(404,'not_found')])
async def test_magnit_gallery_batch_resumes_local_budget_without_revisiting_terminal_angles(
    tmp_path,first_status,first_result,
):
    upstream = GalleryBatchAPI()
    photo_requests = []
    first_url = upstream.galleries[FIRST_SKU][1]
    second_url = upstream.galleries['1002'][1]
    angles = [{'sku':FIRST_SKU,'position':2},{'sku':'1002','position':2}]
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)

    def serve_image(request):
        consume()
        url = str(request.url)
        photo_requests.append(url)
        return httpx.Response(first_status if url == first_url else 200,
            headers={'Content-Type':'image/png'},content=png())

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_image)) as images:
        async with scan_client(tmp_path,upstream,http=images) as client:
            sid = (await submit_snapshot(client,BODY))['snapshot']['id']
            job = {**BODY,'snapshot_id':sid}
            seeded = await submit_snapshot(client,{**job,'snapshot_detail_limit':2})
            saved_details = ledger.details(sid)
            saved_pages = ledger.pages(sid)
            assert seeded['details_attempted'] == 2 and not photo_requests
            assert set(saved_details) == {FIRST_SKU,'1002'}
            upstream.calls.clear()
            initial = await submit_snapshot(client,{**job,'max_requests':3,'snapshot_gallery_batch':angles})
            assert initial['details_attempted'] == 0
            assert initial['stop_reason'] == 'budget'
            assert initial['request_budget']['used'] == 3
            assert initial['pending_gallery_photos'] == angles[1:]
            first,pending = initial['gallery_photos']
            assert {key:first[key] for key in ('sku','position','state','stored')} == (
                angles[0] | {'state':first_result,'stored':True})
            assert {key:pending[key] for key in ('sku','position','state','stored')} == (
                angles[1] | {'state':'unverified','stored':False})
            assert upstream.calls == [upstream.branch_path,upstream.menu_path]
            assert photo_requests == [first_url]
        first_record = ledger.details(sid,FIRST_SKU)[FIRST_SKU]['photo_gallery_observations'][first_url]
        assert first_record['state'] == first_result
        assert 'photo_gallery_observations' not in ledger.details(sid,'1002')['1002']
        upstream.calls.clear()

        # A fresh app has a new transport/cache. The replay must use the durable per-angle observation.
        async with scan_client(tmp_path,upstream,http=images) as client:
            resumed = await submit_snapshot(client,{**job,'max_requests':3,'snapshot_gallery_batch':angles})
            assert resumed['details_attempted'] == 0 and not resumed['stop_reason']
            assert resumed['request_budget']['used'] == 3 and not resumed['pending_gallery_photos']
            first,second = resumed['gallery_photos']
            assert first['state'] == first_result and first['already_checked'] is True
            assert {key:second[key] for key in ('sku','position','state','stored')} == (
                angles[1] | {'state':'working','stored':True})
            route = f'/api/catalog-snapshots/{sid}'
            trace = (await client.get(route,params={'sku':'1002'})).raise_for_status().json()
            actual = trace['detail_observation']['photo_gallery_observations'][second_url]
            assert actual['state'] == 'working' and actual['sha256'] == second['sha256']

    assert upstream.calls == [upstream.branch_path,upstream.menu_path]
    assert photo_requests == [first_url,second_url]
    saved_after = ledger.details(sid)
    assert saved_after[FIRST_SKU]['photo_gallery_observations'] == {first_url:first_record}
    assert saved_after['1002']['photo_gallery_observations'] == {second_url:actual}
    assert {sku:{key:value for key,value in detail.items() if key != 'photo_gallery_observations'}
            for sku,detail in saved_after.items()} == saved_details
    assert ledger.pages(sid) == saved_pages


@pytest.mark.asyncio
@pytest.mark.parametrize(('headers','stop_reason'), [({},'HTTP 403'),({'Retry-After':'60'},'Retry-After')])
async def test_magnit_gallery_batch_stops_at_source_refusal(tmp_path,headers,stop_reason):
    upstream = GalleryBatchAPI()
    photo_requests = []
    angles = [{'sku':FIRST_SKU,'position':2},{'sku':'1002','position':2}]
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)

    def refuse_image(request):
        consume()
        photo_requests.append(str(request.url))
        return httpx.Response(403,headers=headers)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_image)) as images:
        async with scan_client(tmp_path,upstream,http=images) as client:
            sid = (await submit_snapshot(client,BODY))['snapshot']['id']
            job = {**BODY,'snapshot_id':sid}
            await submit_snapshot(client,{**job,'snapshot_detail_limit':2})
            saved_details = ledger.details(sid)
            saved_pages = ledger.pages(sid)
            upstream.calls.clear()
            result = await submit_snapshot(client,{**job,'snapshot_gallery_batch':angles})

    assert result['details_attempted'] == 0 and result['stop_reason'] == stop_reason
    assert result['request_budget']['used'] == 3
    assert result['pending_gallery_photos'] == angles
    rejected, = result['gallery_photos']
    assert {key:rejected[key] for key in ('sku','position','state','stored')} == (
        angles[0] | {'state':'unverified','stored':False})
    assert upstream.calls == [upstream.branch_path,upstream.menu_path]
    assert photo_requests == [upstream.galleries[FIRST_SKU][1]]
    assert ledger.details(sid) == saved_details and ledger.pages(sid) == saved_pages


@pytest.mark.asyncio
@pytest.mark.parametrize(('cause','request_limit','reason','upstream_calls'), [
    ('budget',1,'budget',1),
    ('menu_forbidden',8,'HTTP 403',2),
    ('source_paused',8,'source_paused',0),
])
async def test_magnit_gallery_batch_preserves_all_targets_on_preflight_stop(
    tmp_path,cause,request_limit,reason,upstream_calls,
):
    from grocery.background_maintenance import save_status

    class PreflightAPI(GalleryBatchAPI):
        deny_menu = False

        async def read(self, url, *, method='GET', **kwargs):
            if self.deny_menu and urlsplit(url).path == self.menu_path:
                self.calls.append(self.menu_path)
                consume()
                httpx.Response(403,request=httpx.Request(method,url)).raise_for_status()
            return await super().read(url,method=method,**kwargs)

    upstream = PreflightAPI()
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    angles = [{'sku':FIRST_SKU,'position':2},{'sku':'1002','position':2}]

    def no_photo(request):
        pytest.fail(f'Unexpected photo request during a gallery preflight stop: {request.url}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_photo)) as images:
        async with scan_client(tmp_path,upstream,http=images) as client:
            sid = (await submit_snapshot(client,BODY))['snapshot']['id']
            job = {**BODY,'snapshot_id':sid}
            await submit_snapshot(client,{**job,'snapshot_detail_limit':2})
            saved_details = ledger.details(sid)
            saved_pages = ledger.pages(sid)
            assert all(saved_details[angle['sku']]['photo_gallery']['urls'] for angle in angles)
            upstream.calls.clear()
            upstream.deny_menu = cause == 'menu_forbidden'
            if cause == 'source_paused':
                pause = datetime.now(timezone.utc)+timedelta(minutes=5)
                save_status(tmp_path,{'source_paused_until':{'magnit':pause.timestamp()}})
            result = await submit_snapshot(client,{**job,'max_requests':request_limit,'snapshot_gallery_batch':angles})

    assert result['status'] == 'partial' and result['stop_reason'] == reason
    assert result['details_attempted'] == 0 and result['gallery_photos'] == []
    assert result['pending_gallery_photos'] == angles
    assert result['request_budget']['used'] == upstream_calls
    assert upstream.calls == [upstream.branch_path,upstream.menu_path][:upstream_calls]
    assert ledger.details(sid) == saved_details and ledger.pages(sid) == saved_pages


@pytest.mark.asyncio
async def test_magnit_gallery_batch_skips_card_without_verified_gallery(tmp_path):
    upstream = GalleryBatchAPI()
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    angle = {'sku':'1003','position':1}

    def no_photo(request):
        pytest.fail(f'Unexpected photo request for a SKU without a verified gallery: {request.url}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_photo)) as images:
        async with scan_client(tmp_path,upstream,http=images) as client:
            sid = (await submit_snapshot(client,BODY))['snapshot']['id']
            job = {**BODY,'snapshot_id':sid}
            await submit_snapshot(client,{**job,'snapshot_detail_limit':3})
            details = ledger.details(sid)
            assert details['1003']['last_attempt_state'] == 'verified' and not details['1003'].get('photo_gallery')
            upstream.calls.clear()
            result = await submit_snapshot(client,{**job,'snapshot_gallery_batch':[angle]})

    assert result['details_attempted'] == 0 and not result['pending_gallery_photos']
    assert result['request_budget']['used'] == 2
    rejected, = result['gallery_photos']
    assert {key:rejected[key] for key in ('sku','position','state','stored')} == (
        angle | {'state':'gallery_not_verified','stored':False})
    assert upstream.calls == [upstream.branch_path,upstream.menu_path]
    assert ledger.details(sid) == details


@pytest.mark.asyncio
@pytest.mark.parametrize('overrides', [
    {'snapshot_gallery_batch':[{'sku':FIRST_SKU,'position':2}]*2},
    {'snapshot_gallery_batch':[{'sku':FIRST_SKU,'position':position} for position in range(1,10)]},
    {'snapshot_detail_limit':1},
    {'snapshot_gallery_photo':{'sku':FIRST_SKU,'position':2}},
])
async def test_magnit_gallery_batch_rejects_malformed_or_conflicting_modes(tmp_path,overrides):
    upstream = GalleryBatchAPI()
    async with scan_client(tmp_path,upstream) as client:
        response = await client.post('/api/promotion-scan-jobs/start',json={
            **BODY,'snapshot_id':'a'*32,'snapshot_gallery_batch':[{'sku':FIRST_SKU,'position':2}],**overrides})
    assert response.status_code == 422 and not upstream.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('out_of_stock',[{'quantity':0},{'isMissing':True}],ids=['zero-quantity','missing-marker'])
async def test_magnit_exact_detail_refreshes_catalog_stock_without_replacing_listing(tmp_path,monkeypatch,out_of_stock):
    class StockDetails(MagnitCategoryAPI):
        async def read(self, url, *, method='GET', params=None, **kwargs):
            path = urlsplit(url).path
            if not path.startswith('/webgate/v2/goods/') or '/stores/' not in path:
                return await super().read(url,method=method,params=params,**kwargs)
            consume()
            sku = path.split('/')[4]
            assert method == 'GET' and path.endswith('/stores/'+STORE.id)
            assert params == {'catalogtype':'1','storetype':'1'}
            product = {'id':sku,'name':f'Яйца {sku} 10 шт','storeCode':STORE.id,'catalogType':'1',
                       'pageUrl':f'https://magnit.ru/product/{sku}?shopCode={STORE.id}&shopType=1&catalogType=1'}
            if sku == FIRST_SKU:
                product.update(out_of_stock)
            elif sku == '1003':
                product['quantity'] = 5
            elif sku == '1004':
                product.update(name=f'Яйца {sku} 20 шт',quantity=3)
            return product

    upstream = StockDetails()
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    old_stamp = (datetime.now(timezone.utc)-timedelta(minutes=10)).isoformat()
    async with scan_client(tmp_path,upstream) as client:
        with monkeypatch.context() as listing:
            listing.setattr('grocery.magnit_scan.now',lambda:old_stamp)
            initial = await submit_snapshot(client,BODY)
        sid = initial['snapshot']['id']
        saved_page = ledger.page(sid,0)
        assert initial['snapshot']['freshness']['stock']['stale'] == 40
        read = await submit_snapshot(client,{**BODY,'snapshot_id':sid,'snapshot_detail_limit':4,'max_requests':6})
        assert read['details_attempted'] == 4 and read['request_budget']['used'] == 6
        url = f'/api/catalog-snapshots/{sid}'
        manifest = (await client.get(url)).raise_for_status().json()
        traces = {sku:(await client.get(url,params={'sku':sku})).raise_for_status().json()
                  for sku in (FIRST_SKU,'1002','1003','1004')}

    assert ledger.page(sid,0) == saved_page
    assert manifest['field_coverage']['availability'] == {'confirmed':40,'total':40}
    freshness = manifest['freshness']
    assert freshness['stock'] == {'fresh':2,'stale':38,'expired':0,'unknown':0}
    assert freshness['catalog_availability'] == {'available':1,'unavailable':1,'unknown':38}
    assert manifest['shelf_assortment_complete'] is False
    for sku, availability in ((FIRST_SKU,'unavailable'),('1003','available')):
        trace = traces[sku]
        stock = trace['freshness']['stock']
        assert (stock['state'],stock['availability'],stock['evidence']) == ('fresh',availability,'magnit_exact_pdp')
        assert stock['observed_at'] == trace['detail_observation']['stock_observation']['observed_at']
        assert trace['freshness']['price']['observed_at'] == old_stamp
        assert trace['stock_inference'] is False
    for sku in ('1002','1004'):
        stock = traces[sku]['freshness']['stock']
        assert (stock['state'],stock['availability'],stock['reported_state']) == ('stale','unknown','available')
        assert stock['observed_at'] == old_stamp
        assert 'stock_observation' not in traces[sku]['detail_observation']
    ledger_post_ttl = datetime.fromisoformat(traces['1003']['freshness']['stock']['observed_at'])+timedelta(seconds=301)
    expired = ledger.manifest(sid,clock=ledger_post_ttl)['freshness']
    assert expired['stock']['stale'] == 40
    assert expired['catalog_availability'] == {'available':0,'unavailable':0,'unknown':40}


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix', ['matching', 'reordered', 'foreign-branch'])
async def test_magnit_localizes_empty_prefix_of_short_terminal_category_page(tmp_path, suffix):
    upstream = MagnitCategoryAPI(short_suffix=suffix)
    async with scan_client(tmp_path, upstream) as client:
        result = await submit_snapshot(client, BODY)
        assert result.get('stop_reason') is None, result
        sid = result['snapshot']['id']
        manifest = (await client.get(f'/api/catalog-snapshots/{sid}')).raise_for_status().json()

    assert upstream.short_requests == [(0, 40), (0, 1), (1, 4)]
    assert manifest['level'] == SCOPE and manifest['pages'] == 1 and manifest['reached_tail'] is True
    assert manifest['reported_total'] == 5 and manifest['unique_skus'] == 4
    assert manifest['category_listing']['declared_count_matched'] is False
    assert manifest['published_catalog_complete'] is False
    gap, = manifest['gaps']
    prefix = gap.pop('empty_prefix_probe', None)
    assert gap == {'offset': 0, 'expected': 5, 'received': 4, 'reason': 'source_short_page'}
    if suffix == 'matching':
        assert prefix == {'offset': 0, 'positions': 1, 'prefix_reported_total': 0,
                          'suffix_offset': 1, 'suffix_rows': 4, 'source_next_offset': None}
    else:
        assert prefix is None
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    page = ledger.page(sid, 0)
    assert page.get('empty_prefix_probe') == prefix
    assert [row['sku'] for row in page['rows']] == ['1002', '1003', '1004', '1005']


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_tail', [None, 'foreign-echo', 'foreign-branch',
                                     'changed-resume-variant', 'changed-head-variant'],
                         ids=['complete-category-listing', 'foreign-category-echo', 'foreign-store-row',
                              'changed-resume-variant', 'changed-head-variant'])
async def test_magnit_category_snapshot_resumes_exact_scope_without_publishing_root(tmp_path, bad_tail):
    upstream = MagnitCategoryAPI(bad_tail=bad_tail)
    path = CatalogProgress(tmp_path).path
    ledger = CatalogSnapshots(path)
    root = ledger.start('magnit', STORE.model_dump(), 'magnit_in_store', SORT, 40, revision='synthetic-revision')
    ledger.record(root, store=STORE.model_dump(), channel='magnit_in_store', offset=0, total=1, next_offset=None,
                  rows=[{'sku': '9000', 'name': 'Рис', 'price_state': 'unsupported_price_basis', 'offer': None}],
                  observed_at=now(), source_revision='synthetic-revision')
    assert CatalogGenerations(ledger).finish_snapshot(root)['status'] == 'accepted'

    async with scan_client(tmp_path, upstream) as client:
        initial = await submit_snapshot(client, BODY)
        assert initial['stop_reason'] is None and upstream.pages == [0]
        first = initial['snapshot']
        sid = first['id']
        assert first['level'] == SCOPE and first['unique_skus'] == 40
        assert first['reported_total'] == 41 and first['next_unread_offset'] == 40
        assert first['category_listing']['declared_count_matched'] is False
        assert ledger.context(sid)['category'] == {**EGGS, 'path': [DAIRY, EGGS], 'child_ids': []}
        original_page = ledger.page(sid, 0)
        assert original_page['category_echo'] == EGGS

    upstream.resumed = True
    async with scan_client(tmp_path, upstream) as client:
        resumed = await submit_snapshot(client, {**BODY, 'snapshot_id': sid, 'page_offset': 40})
        assert upstream.pages == {
            'foreign-echo': [0, 0, 40],
            'foreign-branch': [0, 0, 40],
            'changed-resume-variant': [0, 0],
        }.get(bad_tail, [0, 0, 40, 0])
        manifest = (await client.get(f'/api/catalog-snapshots/{sid}')).raise_for_status().json()
        root_manifest = (await client.get(f'/api/catalog-snapshots/{root}')).raise_for_status().json()
        reopened = CatalogSnapshots(path)
        assert reopened.page(sid, 0) == original_page
        assert manifest['level'] == SCOPE and manifest['reported_total'] == 41
        assert manifest['published_catalog_complete'] is False and manifest['shelf_assortment_complete'] is False
        assert manifest['last_valid_generation'] is None and manifest['last_valid_is_this_snapshot'] is False
        assert root_manifest['last_valid_generation']['generation_id'] == root
        assert root_manifest['published_catalog_complete'] is True
        category = manifest['category_listing']
        assert category['id'] == EGGS['id'] and category['title'] == EGGS['title'] and category['path'] == [DAIRY, EGGS]
        assert category['reported_total'] == 41
        assert category['category_echo_verified_for_all_windows'] is True
        if bad_tail:
            expected_reason = {
                'foreign-echo': 'category_context_mismatch',
                'foreign-branch': 'store_context_mismatch',
            }.get(bad_tail, 'snapshot_boundary_changed')
            assert resumed['stop_reason'] == expected_reason
            assert manifest['pages'] == 1 and manifest['unique_skus'] == 40 and manifest['next_unread_offset'] == 40
            assert category['observed_unique_skus'] == 40 and not category['head_rechecked']
            assert not category['head_variants_rechecked']
            assert category['declared_count_matched'] is False and reopened.page(sid, 40) is None
        else:
            assert resumed['stop_reason'] is None
            assert manifest['pages'] == 2 and manifest['unique_skus'] == 41 and manifest['verified_priced_skus'] == 40
            assert manifest['reached_tail'] and manifest['next_unread_offset'] is None
            assert category['observed_unique_skus'] == 41 and category['head_rechecked'] is True
            assert category['head_variants_rechecked'] is True
            assert category['declared_count_matched'] is True
            boundary, = manifest['resume_boundary_checks']
            assert boundary['variants_rechecked'] is True
            tail = reopened.page(sid, 40)
            assert tail['category_echo'] == EGGS and tail['category_head_replay']
            assert tail['category_head_replay']['ordered_variants_sha256'] == boundary['ordered_variants_sha256']
            conditional = (await client.get(f'/api/catalog-snapshots/{sid}',
                                            params={'sku': CONDITIONAL_SKU})).raise_for_status().json()
            assert conditional['state'] == 'no_comparable_price'
            assert conditional['published_quantity_price'] == {
                'condition': 'от 2 шт по карте', 'minimum_quantity': 2, 'requires_loyalty': True,
                'advertised_price_rub': 89.99, 'minimum_total_rub': 179.98,
            }
            enriched = await submit_snapshot(client, {**BODY, 'snapshot_id': sid, 'snapshot_detail_limit': 1})
            assert enriched.get('stop_reason') is None and enriched.get('details_attempted') == 1, enriched
            trace = (await client.get(f'/api/catalog-snapshots/{sid}', params={'sku': FIRST_SKU})).raise_for_status().json()
            assert trace['detail_observation']['category_ids'] == ['115651']
            assert '115651' not in trace['listing_category_ids']


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy',[False,True])
async def test_magnit_snapshot_resume_only_compares_child_ids_when_previously_observed(tmp_path,monkeypatch,legacy):
    from grocery.magnit_scan import current_category

    upstream = MagnitCategoryAPI(bad_tail=None)
    if legacy:
        async def old_category(*args):
            category = await current_category(*args)
            category.pop('child_ids')
            category.pop('menu_sha256', None)
            category.pop('menu_observed_at', None)
            category.pop('menu_first_observed_at', None)
            return category

        with monkeypatch.context() as legacy_patch:
            legacy_patch.setattr('grocery.magnit_scan.current_category',old_category)
            async with scan_client(tmp_path,upstream) as client:
                initial = await submit_snapshot(client,BODY)
    else:
        async with scan_client(tmp_path,upstream) as client:
            initial = await submit_snapshot(client,BODY)

    ident = initial['snapshot']['id']
    ledger = CatalogSnapshots(CatalogProgress(tmp_path).path)
    context = ledger.context(ident)
    first_page = ledger.page(ident,0)
    upstream.add_child = True
    async with scan_client(tmp_path,upstream) as client:
        resumed = await submit_snapshot(client,{**BODY,'snapshot_id':ident,'page_offset':40})
    assert ledger.context(ident)==context and ledger.page(ident,0)==first_page
    if legacy:
        assert resumed['snapshot']['category_listing']['declared_count_matched']
        assert 'child_ids' not in resumed['snapshot']['category_listing']
    else:
        assert resumed['stop_reason']=='snapshot_context_changed' and upstream.pages==[0]
        assert ledger.page(ident,40) is None
