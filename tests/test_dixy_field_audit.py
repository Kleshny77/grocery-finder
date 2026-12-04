from datetime import datetime
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from grocery.catalog_progress import CatalogProgress
from tests.test_dixy_detail_fields import nutrition_block


STAMP = '2020-12-04T00:20:00+00:00'
STORE = {'id': '1291', 'address': 'Москва, Тестовая улица, 9'}
QUERY = 'каталог'
FIRST = '2000001001'
SECOND = '2000001002'
PHOTO = '/upload/iblock/test/curd.webp'


@pytest.fixture
def audit(monkeypatch):
    script = Path(__file__).resolve().parents[1] / 'inspect-dixy-fields.py'
    spec = importlib.util.spec_from_file_location('dixy_field_audit_cli', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'REQUEST_INTERVAL', 0)
    return module


def archive(tmp_path):
    runtime = tmp_path / 'archive'
    runtime.mkdir()
    args = SimpleNamespace(runtime=runtime, report=tmp_path / 'fields.json', store=STORE['id'],
                           query=QUERY, max_cards=2, seconds=10)
    progress = CatalogProgress(runtime)
    prices = {}
    for ending in range(1, 7):
        article = str(2000001000 + ending)
        prices[article] = {'id': str(91000 + ending), 'name': f'Творог {ending}, 450 г',
                           'url': f'https://dixy.ru/product/tvorog-{article}/', 'price_rub': 99.9,
                           'price_context_method': 'dixy_http_address_card', 'sales_channel': 'direct',
                           'price_basis': 'package', 'price_audience': 'public', 'observed_at': STAMP}
    prices['2000001003']['price_audience'] = 'personal'
    prices['2000001004']['price_basis'] = 'kg'
    prices['2000001005']['url'] = 'https://dixy.ru/product/tvorog-2000001015/'
    prices['2000001006']['price_context_method'] = 'network_index'
    progress.record('dixy', STORE, 'dixy_http_store', QUERY, prices, total=9, complete=True,
                    observed_at=datetime.fromisoformat(STAMP).timestamp(),
                    scope='network_index_then_store_article_prices', sku_prices=prices)
    return args, progress.path, prices


def page(article, evidence, *, with_photo=False):
    product = {'id': int(evidence['id']), 'xml_id': article, 'url': evidence['url'], 'title': evidence['name'],
               'renderedProps': nutrition_block(), 'src': PHOTO if with_photo else None,
               'previews': [{'src': '/upload/iblock/test/back.webp'}] if with_photo else []}
    return httpx.Response(200, headers={'Content-Type': 'text/html; charset=utf-8'},
                         text=f'<script>module.initElementData({json.dumps(product, ensure_ascii=False)});</script>')


def use_mock_transport(audit, monkeypatch, handle):
    instances = []

    class Transport:
        def __init__(self, _runtime):
            self.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            instances.append(self)

        async def close(self):
            await self.http.aclose()

    monkeypatch.setattr(audit, 'Transport', Transport)
    return instances


@pytest.mark.asyncio
@pytest.mark.parametrize('denial', [403, 429])
async def test_dixy_photo_denial_keeps_confirmed_fields_and_blocks_report_retry(tmp_path, monkeypatch, audit, denial):
    args, ledger, prices = archive(tmp_path)
    original = ledger.read_bytes()
    calls = []

    def handle(request):
        assert request.method == 'GET'
        calls.append(str(request.url))
        if str(request.url) == prices[FIRST]['url']:
            return page(FIRST, prices[FIRST], with_photo=True)
        assert request.url.host == 'dixy.ru' and request.url.path == PHOTO
        return httpx.Response(denial, text='private-fixture-sentinel')

    transports = use_mock_transport(audit, monkeypatch, handle)
    result = await audit.run(args)
    assert calls == [prices[FIRST]['url'], f'https://dixy.ru{PHOTO}']
    assert result['last_run'] == {'status': 'source_restricted', 'requests': 2, 'http_status': denial}
    saved = args.report.read_bytes()
    report = json.loads(saved)
    assert set(report['observations']) == {FIRST}
    detail = report['observations'][FIRST]
    assert detail['status'] == 'verified' and detail['exact_name'] == prices[FIRST]['name']
    assert detail['nutrition'] == {'basis': '100g', 'kcal': 121, 'protein': 16, 'fat': 0, 'carbs': 3}
    assert detail['pending'] is True and not detail.get('photo')
    assert result['catalog_fields']['nutrition'] == {'confirmed': 1, 'total': 2, 'bases': {'100g': 1, '100ml': 0}}
    assert result['catalog_fields']['working_photo'] == {'confirmed': 0, 'total': 2}
    assert b'private-fixture-sentinel' not in saved

    with pytest.raises(ValueError, match='Источник ограничил'):
        await audit.run(args)
    assert len(transports) == 1 and transports[0].http.is_closed
    assert len(calls) == 2 and args.report.read_bytes() == saved and ledger.read_bytes() == original


@pytest.mark.asyncio
async def test_dixy_audit_resumes_only_the_remaining_read_only_archive_anchors(tmp_path, monkeypatch, audit):
    args, ledger, prices = archive(tmp_path)
    args.max_cards = 1
    original = ledger.read_bytes()
    accepted = {prices[sku]['url']: sku for sku in (FIRST, SECOND)}
    calls = []

    def handle(request):
        assert request.method == 'GET'
        calls.append(str(request.url))
        sku = accepted[str(request.url)]
        return page(sku, prices[sku])

    transports = use_mock_transport(audit, monkeypatch, handle)
    first = await audit.run(args)
    saved = json.loads(args.report.read_bytes())
    assert calls == [prices[FIRST]['url']]
    assert set(saved['anchors']) == {FIRST, SECOND}
    assert first['context']['network_index_candidates_read'] == 6 and first['context']['anchor_skus'] == 2
    assert first['last_run']['status'] == 'card_limit' and first['public_details_pending'] == 1

    resumed = await audit.run(args)
    assert calls == [prices[FIRST]['url'], prices[SECOND]['url']]
    assert resumed['last_run'] == {'status': 'complete_sample', 'requests': 1, 'http_status': None}
    assert resumed['public_details_pending'] == 0
    observations = json.loads(args.report.read_bytes())['observations']
    assert set(observations) == {FIRST, SECOND} and observations[FIRST] == saved['observations'][FIRST]
    assert len(transports) == 2 and all(instance.http.is_closed for instance in transports)
    assert ledger.read_bytes() == original

    report = json.loads(args.report.read_bytes())
    report['observations'][FIRST], report['observations'][SECOND] = observations[SECOND], observations[FIRST]
    args.report.write_text(json.dumps(report), encoding='utf-8')
    with pytest.raises(ValueError, match='расходятся с сохранёнными артикулами'):
        await audit.run(args)
    assert len(transports) == 2
