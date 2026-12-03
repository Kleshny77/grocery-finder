import asyncio
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
from grocery.dixy import Dixy
from grocery.dixy_native import DixyNative, article_failure, product_rows
from grocery.models import SearchRequest, SourceResult, now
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
    request = SearchRequest(query='молоко', per_source_limit=10)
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


@pytest.mark.asyncio
async def test_native_ambiguous_store_stops_before_reading_prices(monkeypatch):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])
    req = SearchRequest(query='молоко', location={'latitude':55.797912,'longitude':37.728153,'radius_m':100})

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
    assert article_failure([],[],candidate,store) == 'article_not_in_store_response'
    assert article_failure([RAW],[],candidate,store) == 'variant_mismatch'
    assert article_failure([RAW],[{**RAW,'hidePrice':True}],candidate,store) == 'price_hidden'
    assert article_failure([RAW],[{**RAW,'store':{'storeAddress':'Другой филиал'}}],candidate,store) == 'store_context_unverified'


@pytest.mark.asyncio
async def test_exact_price_retry_skips_priced_articles_without_advancing_catalog(monkeypatch):
    reader = DixyNative(SimpleNamespace(), target_ids=['1523'])
    req = SearchRequest(query='молоко', per_source_limit=10)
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
        return {'products':[deepcopy(RAW)]}

    monkeypatch.setattr(Dixy, '_index', index)
    monkeypatch.setattr(reader, 'read', read)
    result = await reader.read_catalog(req)
    assert articles == [str(RAW['xml_id'])]
    assert result.offers[0].store_context_verified
    assert not result.browser_evidence['pagination']
    assert result.browser_evidence['price_retry'] == {
        'attempted_ids':articles,'unresolved_ids':[],'next_offset':22,'stop_reason':None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('native_available', [True, False])
async def test_selected_dixy_missing_detail_uses_the_same_branch_catalog(monkeypatch, native_available):
    from grocery.selected_refresh import DixySelected, refresh
    req = SearchRequest(query=RAW['title'])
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
    result=await reader.read_catalog(SearchRequest(query='молоко'))
    assert not result.offers and result.truncated
    assert [b['state'] for b in result.browser_evidence['branches']] == ['unavailable','not_read']
