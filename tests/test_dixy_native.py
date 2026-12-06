import asyncio
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
from tests.retail_requests import retail_search_request
from grocery.budget import Budget, consume, current_budget
from grocery.dixy import Dixy
from grocery.dixy_native import DixyNative, article_failure, product_rows
from grocery.models import SourceResult, now
from grocery.transport import NetworkBlocked

RAW = json.loads((Path(__file__).parent / 'fixtures/dixy-native-product.json').read_text())
ADDRESS = RAW['store']['storeAddress']


@pytest.mark.asyncio
async def test_native_directory_and_response_address_are_independent(monkeypatch):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])
    async def index(*args):
        return dict(products=[dict(id=RAW['xml_id'], name=RAW['title'])], offset=0, limit=10,
                    total=1, observed_at='2026-11-16T11:00:00Z')
    monkeypatch.setattr(Dixy, '_index', index)
    calls = []
    async def read(command):
        calls.append(command)
        if command['action'] == 'stores':
            return {'items': [dict(id='1523', geometry={'coordinates':[55.797912,37.728153]},
                                   properties={'balloonContentBody':ADDRESS})]}
        if command['action'] == 'select':
            assert command == {'action':'select','store_id':'1523'}
            return {'selection_sent':True}
        return {'products':[deepcopy(RAW)]}
    monkeypatch.setattr(reader, 'read', read)
    request = retail_search_request(query='молоко', per_source_limit=10)
    result = await reader.read_catalog(request)
    assert len(result.offers) == 1 and result.offers[0].price_rub == 119.99
    offer = result.offers[0]
    assert offer.store.id == '1523' and offer.store_context_verified
    assert offer.availability == 'unknown' and offer.stock is None
    assert offer.sales_channel == 'dixy_web_store'
    assert result.browser_evidence['pagination'][0]['next_offset'] == 0
    # A changed response address must not survive as a branch offer.
    async def wrong(command):
        data = await read(command)
        if command['action'] == 'search':
            data['products'][0]['store']['storeAddress'] = 'Другой магазин'
        return data
    monkeypatch.setattr(reader, 'read', wrong)
    result = await reader.read_catalog(request)
    assert not result.offers
    assert result.browser_evidence['branches'][0]['state'] == 'context_mismatch'
    reader.continuation_state = result.browser_evidence['pagination'][0]
    result = await reader.read_catalog(request)
    state = result.browser_evidence['pagination'][0]
    assert state['product_ids'] == state['unresolved_product_ids'] == [RAW['xml_id']]
    assert not result.offers
    assert state['sku_categories'] == {}

    async def hidden(command):
        data = await read(command)
        if command['action'] == 'search':
            data['products'][0].update(hidePrice=True, section_id='39')
        return data

    monkeypatch.setattr(reader, 'read', hidden)
    result = await reader.read_catalog(request)
    state, = result.browser_evidence['pagination']
    assert state['sku_categories'] == {RAW['xml_id']: ['39']}
    assert state['dixy_card_observations'][RAW['xml_id']]['category_id'] == '39'
    assert state['unresolved_reasons'] == {RAW['xml_id']: 'price_hidden'}
    assert not result.offers
    assert not result.catalog_price_evidence

    monkeypatch.setattr(reader, 'read', read)
    result = await reader.read_catalog(request.model_copy(update={'query':'творог'}))
    assert not result.offers
    proof, = result.catalog_price_evidence
    assert proof.sales_channel == 'dixy_web_store' and proof.store_context_verified
    assert proof.price_context_method == 'native_store_directory_and_product_address'
    assert proof.price_rub == 119.99


def test_malformed_empty_catalog_is_not_no_matches():
    assert product_rows({'query':'123','hasCategories':False,'template':'native'},'123') == []
    with pytest.raises(NetworkBlocked):
        product_rows({'query':'another','hasCategories':False,'template':'native'},'123')
    with pytest.raises(NetworkBlocked):
        product_rows([], '123')


@pytest.mark.asyncio
@pytest.mark.parametrize('reply,state,returned,addressed', [
    ('empty','no_matches',0,0),
    ('hidden','prices_unverified',1,1),
    ('weighted','prices_unverified',1,1),
    ('wrong','context_mismatch',1,0),
    ('mixed','prices_unverified',2,1),
    ('invalid','unavailable',None,None),
])
async def test_native_search_distinguishes_empty_from_unpriced_suggestions(monkeypatch,reply,state,returned,addressed):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])
    request = retail_search_request(query='молоко',per_source_limit=10)

    async def index(*args):
        return {'products':[{'id':RAW['xml_id'],'name':RAW['title']}], 'offset':0, 'limit':10,
                'total':3,'observed_at':now()}

    async def read(command):
        if command['action'] == 'stores':
            return {'items': [dict(id='1523',geometry={'coordinates':[55.797912,37.728153]},
                                   properties={'balloonContentBody':ADDRESS})]}
        if command['action'] == 'select':
            return {'selection_sent':True}
        assert command == {'action':'search','query':request.query}
        wrong = deepcopy(RAW)
        wrong['store']['storeAddress'] = 'Другой магазин'
        hidden = {**RAW,'hidePrice':True}
        return {'products': {'empty':[], 'hidden':[hidden], 'wrong':[wrong], 'mixed':[hidden,wrong],
                             'weighted':[{**RAW,'symbol':'кг'}], 'invalid':[42]}[reply]}

    monkeypatch.setattr(Dixy,'_index',index)
    monkeypatch.setattr(reader,'read',read)
    result = await reader.read_catalog(request)
    branch, = result.browser_evidence['branches']
    assert branch['state'] == state
    assert branch.get('suggestions_returned') == returned
    assert branch.get('suggestions_confirmed_for_store') == addressed
    assert not result.offers and not result.catalog_price_evidence
    if reply == 'invalid':
        assert result.browser_evidence['read_failure']['code'] == 'schema_changed'


@pytest.mark.asyncio
@pytest.mark.parametrize('empty',[False,True])
async def test_exact_native_start_saves_cards_for_requested_store_before_continuation(monkeypatch,empty):
    reader = DixyNative(SimpleNamespace())
    calls = []

    async def index(*args):
        return {'products':[{'id':RAW['xml_id'],'name':RAW['title']}], 'offset':0, 'limit':10, 'total':2,
                'observed_at':now()}

    async def read(command):
        calls.append(command)
        if command['action'] == 'stores':
            return {'items': [dict(id='1523', geometry={'coordinates':[55.797912,37.728153]},
                                   properties={'balloonContentBody':ADDRESS}),
                              dict(id='1291', geometry={'coordinates':[55.798111,37.728200]},
                                   properties={'balloonContentBody':'Москва, Тестовая улица, д. 2'})]}
        if command['action'] == 'select':
            assert command == {'action':'select','store_id':'1523'}
            return {'selection_sent':True}
        assert command == {'action':'search','query':RAW['xml_id']}
        return {'products':[] if empty else [deepcopy(RAW)]}

    monkeypatch.setattr(Dixy, '_index', index)
    monkeypatch.setattr(reader, 'read', read)
    request = retail_search_request(query='молоко', sources=['dixy'], dixy_store_id='1523', location={
        'latitude':55.797912, 'longitude':37.728153, 'radius_m':100,
    })
    result = await reader.read_catalog(request)
    assert [entry['action'] for entry in calls] == ['stores','select','search']
    cursor, = result.browser_evidence['pagination']
    branch, = result.browser_evidence['branches']
    assert cursor['next_offset'] == 1 and cursor['pages_read'] == 1
    assert branch['sales_channel']=='dixy_web_store'
    if empty:
        assert not result.offers and not result.catalog_price_evidence
        assert branch['state']=='prices_unverified'
        assert cursor['dixy_card_observations']=={}
        assert cursor['unresolved_reasons']=={RAW['xml_id']:'empty_article_response'}
    else:
        verified, = [*result.offers, *result.catalog_price_evidence]
        assert verified.store_context_verified and verified.store.id == '1523'
        assert branch['state']=='offers'
        assert set(cursor['dixy_card_observations']) == {RAW['xml_id']}
    assert result.browser_evidence['official_nearby_store_records'] == 2
    calls.clear()
    missing = await reader.read_catalog(request.model_copy(update={'dixy_store_id':'9999999'}))
    assert missing.error_code == 'store_context_unverified' and not missing.stores and not missing.offers
    assert calls == [{'action':'stores'}]


@pytest.mark.asyncio
async def test_native_ambiguous_store_stops_before_reading_prices(monkeypatch):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])
    req = retail_search_request(query='молоко', location={'latitude':55.797912,'longitude':37.728153,'radius_m':100})

    async def read(command):
        assert command == {'action':'stores'}
        return {'items':[
            dict(id='1523', geometry={'coordinates':[55.797912,37.728153]},
                 properties={'balloonContentBody':ADDRESS}),
            dict(id='1524', geometry={'coordinates':[55.85,37.728153]},
                 properties={'balloonContentBody':ADDRESS}),
        ]}

    async def index(*args, **kwargs):
        pytest.fail('A selected store must be unambiguous before reading the index')

    monkeypatch.setattr(reader, 'read', read)
    monkeypatch.setattr(Dixy, '_index', index)
    result = await reader.read_catalog(req)
    assert result.error_code == 'store_context_unverified' and not result.offers
    assert result.browser_evidence['branches'][0]['state'] == 'context_mismatch'


def test_dixy_retry_diagnostics_keep_missing_article_hidden_price_and_wrong_store_separate():
    candidate = {'id':RAW['xml_id'],'name':RAW['title']}
    store = SimpleNamespace(address=ADDRESS)
    assert article_failure([],[],candidate,store) == 'empty_article_response'
    assert article_failure([RAW],[],candidate,store) == 'variant_mismatch'
    assert article_failure([RAW],[{**RAW,'hidePrice':True}],candidate,store) == 'price_hidden'
    assert article_failure([RAW],[{**RAW,'store':{'storeAddress':'Другой филиал'}}],candidate,store) == 'store_context_unverified'


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'price_hidden', 'store_context_unverified'])
async def test_exact_price_retry_skips_priced_articles_without_advancing_catalog(monkeypatch, failure):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])
    req = retail_search_request(query='молоко', per_source_limit=10)
    store = dict(id='1523', geometry={'coordinates':[55.797912,37.728153]},
                 properties={'balloonContentBody':ADDRESS})
    reader.continuation_state = {'store':Dixy._store(store, req).model_dump(), 'next_offset':20, 'limit':10}
    reader.price_retry_ids = {str(RAW['xml_id'])}
    articles = []

    async def index(self, request, offset, limit):
        assert offset == 20 and limit == 10
        return {'products':[{'id':'already-priced','name':'Молоко 900 мл'},
                            {'id':RAW['xml_id'],'name':RAW['title']}],
                'offset':offset,'limit':limit,'total':40}

    async def read(command):
        if command['action'] == 'stores':
            return {'items':[store]}
        if command['action'] == 'select':
            assert command['store_id'] == '1523'
            return {'selection_sent':True}
        articles.append(command['query'])
        card = deepcopy(RAW)
        if failure == 'price_hidden':
            card['hidePrice'] = True
        elif failure == 'store_context_unverified':
            card['store']['storeAddress'] = 'Другой филиал'
        return {'products':[card]}

    monkeypatch.setattr(Dixy, '_index', index)
    monkeypatch.setattr(reader, 'read', read)
    result = await reader.read_catalog(req)
    sku = str(RAW['xml_id'])
    assert articles == [sku]
    assert not result.browser_evidence['pagination']
    retry = result.browser_evidence['price_retry']
    assert retry['attempted_ids'] == articles and retry['next_offset'] == 22 and retry['stop_reason'] is None
    if failure:
        assert not result.offers and not result.catalog_price_evidence
        assert retry['unresolved_ids'] == [sku] and retry['unresolved_reasons'] == {sku:failure}
    else:
        assert result.offers[0].store_context_verified and retry['unresolved_ids'] == []
    if failure == 'store_context_unverified':
        assert 'dixy_card_observations' not in retry
    else:
        card = retry['dixy_card_observations'][sku]
        assert set(retry['dixy_card_observations']) == {sku}
        assert card['sku'] == sku and card['store_id'] == '1523' and card['store_address'] == ADDRESS
        assert card['exact_name'] == RAW['title'] and card['product_id'] == str(RAW['id'])
        assert card['url'].endswith(RAW['url']) and card['observed_at']


@pytest.mark.asyncio
@pytest.mark.parametrize(('retry','failure_action','status','code','limit'), [
    (True, 'select', 503, 'catalog_read_failed', 6),
    (True, 'search', 401, 'needs_login', 6),
    (True, 'search', 403, 'http_forbidden', 6),
    (True, 'search', 429, 'rate_limited', 6),
    (True, 'search', 0, 'catalog_read_failed', 6),
    (True, 'search', None, 'request_budget', 3),
    (False, 'search', 503, 'catalog_read_failed', 6),
])
async def test_native_failure_preserves_stage_http_and_cursor(monkeypatch, retry, failure_action, status, code, limit):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])
    req = retail_search_request(query='молоко')
    store = dict(id='1523', geometry={'coordinates':[55.797912,37.728153]},
                 properties={'balloonContentBody':ADDRESS})
    reader.continuation_state = {'store': Dixy._store(store, req).model_dump(), 'next_offset': 20, 'limit': 10}
    article = str(RAW['xml_id'])
    if retry:
        reader.price_retry_ids = {article, 'next-article'}
    commands = []

    async def index(self, request, offset, limit):
        consume()
        return {'products': [{'id': article, 'name': RAW['title']}, {'id': 'next-article', 'name': 'Молоко 900 мл'}],
                'offset':offset,'limit':limit,'total':40,'observed_at':now()}

    async def drain():
        pass

    async def receive(_timeout):
        command = commands[-1]
        if command['action'] == failure_action and (retry or command['query'] != article):
            return {'status': status, 'data': {'private': 'private response body'}}
        payload = {'stores': {'items': [store]}, 'select': {'selection_sent': True},
                   'search': {'products': [deepcopy(RAW)]}}[command['action']]
        return {'status': 200, 'data': payload}

    reader.process = SimpleNamespace(stdin=SimpleNamespace(write=lambda data: commands.append(json.loads(data)), drain=drain))
    monkeypatch.setattr(Dixy, '_index', index)
    monkeypatch.setattr(reader, 'receive', receive)
    budget = Budget(limit)
    token = current_budget.set(budget)
    try:
        result = await reader.read_catalog(req)
    finally:
        current_budget.reset(token)

    stage = 'store_selection' if failure_action == 'select' else 'article'
    expected = {'stage': stage, 'code': code}
    if status:
        expected['http_status'] = status
    evidence = result.browser_evidence
    assert evidence['read_failure'] == expected
    assert 'private response body' not in result.model_dump_json()
    assert budget.used == len(commands) + 1
    if retry:
        assert [c['action'] for c in commands] == ['stores', 'select'] + (['search'] if failure_action == 'search' and status is not None else [])
        assert evidence['price_retry']['attempted_ids'] == []
        assert evidence['price_retry']['next_offset'] == 20
        assert evidence['price_retry']['read_failure'] == expected
    else:
        assert [c['action'] for c in commands] == ['stores', 'select', 'search', 'search']
        cursor, = evidence['pagination']
        assert cursor['product_ids'] == [article] and cursor['next_offset'] == 21
        assert cursor['read_failure'] == expected


@pytest.mark.asyncio
async def test_native_index_denial_stops_before_selecting_store(monkeypatch):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])

    async def read(command):
        assert command == {'action':'stores'}
        return {'items': [dict(id='1523', geometry={'coordinates':[55.797912,37.728153]},
                               properties={'balloonContentBody':ADDRESS})]}

    async def denied_index(*args):
        request = httpx.Request('GET', 'https://example.test/?private_parameter=hidden')
        httpx.Response(429, request=request).raise_for_status()

    monkeypatch.setattr(reader, 'read', read)
    monkeypatch.setattr(Dixy, '_index', denied_index)
    result = await reader.read_catalog(retail_search_request(query='молоко'))
    assert result.error_code == 'rate_limited'
    assert result.browser_evidence == {'failure_scope': 'source',
        'read_failure': {'stage': 'index', 'code': 'rate_limited', 'http_status': 429}}
    assert 'private_parameter' not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [403, 0])
async def test_worker_startup_diagnostic_has_only_actual_http_status(tmp_path, monkeypatch, status):
    reader = DixyNative(SimpleNamespace(runtime=tmp_path))
    executable = tmp_path / 'fixture-executable'
    executable.touch()
    (tmp_path / 'background-dixy.json').write_text(json.dumps({
        'enabled': True, 'python': str(executable), 'browser': str(executable),
    }))

    async def create_process(*args, **kwargs):
        return SimpleNamespace(returncode=0)

    async def receive(_timeout):
        return {'ready': False, 'http_status': status, 'error': 'private response body'}

    async def fail_if_called():
        pytest.fail('A startup rejection must stop before any catalog requests')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', create_process)
    monkeypatch.setattr(reader, 'receive', receive)
    result = await reader._run_worker(fail_if_called, 1)
    expected = {'stage': 'startup', 'code': 'http_forbidden' if status else 'access_check'}
    if status:
        expected['http_status'] = status
    assert result.browser_evidence['read_failure'] == expected
    assert result.browser_evidence.get('http_status') == (status or None)
    assert 'private response body' not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize('native_available', [True, False])
async def test_selected_dixy_missing_detail_uses_the_same_branch_catalog(monkeypatch, native_available):
    from grocery.selected_refresh import DixySelected, refresh
    req = retail_search_request(query=RAW['title'])
    store = Dixy._store({'id':'1523','geometry':{'coordinates':[55.797912,37.728153]},
                         'properties':{'balloonContentBody':ADDRESS}}, req)
    parsed, _, _ = Dixy.parse_offers(store, req, [{**RAW,'_observed_at':now(),'_evidence':'https://dixy.ru/'}])
    old = parsed[0].model_copy(update={'sales_channel':'dixy_web_store'})

    async def missing(*_):
        request = httpx.Request('GET', old.url)
        raise httpx.HTTPStatusError('Missing card', request=request, response=httpx.Response(404, request=request))

    async def native(self, items):
        assert items == [old]
        if native_available:
            return [old.model_copy(update={'observed_at':now(),'availability':'unknown'})]
        return SourceResult(source='dixy',status='network_blocked')

    monkeypatch.setattr('grocery.selected_refresh.read_dixy', missing)
    monkeypatch.setattr(DixySelected, 'search', native)
    engine = SimpleNamespace(transport=SimpleNamespace(), search_lock=asyncio.Lock())
    row, = (await refresh(engine, [old], req))['items']
    assert row['status'] == ('refreshed' if native_available else 'network_blocked')
    if native_available:
        assert row['current']['store']['id'] == '1523'


@pytest.mark.asyncio
async def test_failure_keeps_unread_branches_visible(monkeypatch):
    reader = DixyNative(SimpleNamespace())
    async def index(*args):
        raise ValueError('No index')
    monkeypatch.setattr(Dixy, '_index', index)
    async def read(command):
        if command['action'] == 'stores':
            return {'items':[dict(id=str(i),geometry={'coordinates':[55.8084,37.7601]},
                                  properties={'balloonContentBody':str(i)}) for i in [1,2]]}
        raise NetworkBlocked('blocked')
    monkeypatch.setattr(reader,'read',read)
    result=await reader.read_catalog(retail_search_request(query='молоко'))
    assert not result.offers and result.truncated
    assert [b['state'] for b in result.browser_evidence['branches']] == ['unavailable','not_read']
