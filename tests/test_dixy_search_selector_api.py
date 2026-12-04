import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from grocery.eda import MultiCatalog
from grocery.engine import Engine
from grocery.jobs import SearchJobs
from grocery.models import SearchRequest, SourceResult, Store


LOCATION = {'address': 'Контроль', 'latitude': 55.75, 'longitude': 37.6, 'radius_m': 2000, 'source': 'test'}


@pytest.mark.parametrize('bad_id', ['', '0', '01604', '1604\n', '١٦٠٤', '1234567890123', 1604])
def test_dixy_selector_requires_positive_ascii_id(bad_id):
    with pytest.raises(ValidationError):
        SearchRequest(query='творог', sources=['dixy'], dixy_store_id=bad_id)


@pytest.mark.parametrize('sources, pyaterochka_store', [(None, None), (['magnit'], None), (['dixy'], 'T001')])
def test_dixy_selector_requires_an_explicit_source(sources, pyaterochka_store):
    with pytest.raises(ValidationError):
        SearchRequest(query='творог', sources=sources, dixy_store_id='1604', pyaterochka_store=pyaterochka_store)


def test_dixy_selector_preserves_legacy_search_fingerprint():
    original = SearchRequest(query='творог', sources=['dixy'], location=LOCATION)
    assert SearchJobs._fingerprint(original) == 'b09e1add9a7da1597c5d22958b5e20ac249c3469a2290219438eadfc72ae70ba'
    assert 'dixy_store_id' not in original.model_dump()
    first = SearchRequest.model_validate(original.model_dump() | {'dixy_store_id': '1604'})
    second = SearchRequest.model_validate(original.model_dump() | {'dixy_store_id': '5263'})
    assert first.model_dump()['dixy_store_id'] == '1604'
    assert len({SearchJobs._fingerprint(request) for request in (original, first, second)}) == 3


@pytest.mark.asyncio
async def test_selected_dixy_stores_use_separate_cache_entries_and_native_channel(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    direct_ids, configured_queries = [], []

    async def direct(request):
        direct_ids.append(request.dixy_store_id)
        store = Store(id=request.dixy_store_id, name='Дикси', address='Контроль')
        return SourceResult(source='dixy', status='partial', stores=[store])

    async def non_direct(*args):
        configured_queries.append(args)
        return SourceResult(source='dixy', status='partial')

    engine.providers['dixy'] = MultiCatalog('dixy', SimpleNamespace(search=direct), None,
                                             SimpleNamespace(search=non_direct))
    monkeypatch.setitem(engine.pomerado.configured, 'dixy', {})
    monkeypatch.setattr(engine.pomerado, 'search', non_direct)
    request = SearchRequest(query='творог', sources=['dixy'], location=LOCATION, refresh=False)
    try:
        broad = await engine.run_source('dixy', request)
        assert not broad.stores
        assert len(configured_queries) == 1
        for expected in ('1604', '5263', '1604'):
            selected = SearchRequest.model_validate(request.model_dump() | {'dixy_store_id': expected})
            result = await engine.run_source('dixy', selected)
            assert [store.id for store in result.stores] == [expected]
        assert direct_ids == ['1604', '5263']
        assert len(configured_queries) == 1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_dixy_selector_passes_through_both_mcp_tools(monkeypatch):
    from grocery import proxy, server

    requests = []

    async def start(request, **kwargs):
        requests.append(request)
        return {'status': 'accepted'}

    monkeypatch.setattr(server.jobs, 'start', start)
    monkeypatch.setattr(proxy, 'ensure_server', lambda: None)
    client_type = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, 'AsyncClient', lambda **kwargs: client_type(
        transport=httpx.ASGITransport(app=server.app), **kwargs))

    for module in (proxy, server):
        result = await module.search_groceries('творог', zone='pokra', radius_m=1700,
                                               sources=['magnit', 'dixy'], dixy_store_id='1604')
        assert result == {'status': 'accepted'}
        tool = next(tool for tool in await module.mcp.list_tools() if tool.name == 'search_groceries')
        source_id = tool.inputSchema['properties']['dixy_store_id']['anyOf'][0]
        assert source_id['type'] == 'string' and source_id['pattern'] == r'^[1-9][0-9]{0,11}$'
    assert [(request.dixy_store_id, request.sources, request.location.radius_m) for request in requests] == [
        ('1604', ['magnit', 'dixy'], 1700), ('1604', ['magnit', 'dixy'], 1700),
    ]


def test_cli_preserves_explicit_dixy_scope_and_radius(monkeypatch, capsys):
    from grocery import proxy

    responses = []

    def post(url, *, json, timeout):
        responses.append(json)
        return httpx.Response(200, json={'status': 'accepted'}, request=httpx.Request('POST', url))

    path = Path(__file__).resolve().parents[1] / 'search.py'
    monkeypatch.setattr(proxy, 'ensure_server', lambda: None)
    monkeypatch.setattr(httpx, 'post', post)
    monkeypatch.setattr(sys, 'argv', [str(path), 'творог', '--zone', 'pokra', '--radius', '1700',
                                      '--sources', 'magnit,dixy', '--dixy-store-id', '1604'])
    runpy.run_path(str(path))
    payload, = responses
    assert payload['dixy_store_id'] == '1604'
    assert payload['sources'] == ['magnit', 'dixy'] and payload['location']['radius_m'] == 1700
    assert 'accepted' in capsys.readouterr().out
