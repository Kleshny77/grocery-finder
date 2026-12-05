from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import httpx
import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.dixy_field_store import DixyProductFields
from grocery.dixy_progress import address_field_anchors, exact_nutrition, pass_field_coverage
from grocery.engine import Engine
from grocery.models import Nutrition, now
from tests.test_dixy_detail_fields import nutrition_block
from tests.test_magnolia_category import category_api
from tests.test_product_media import png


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


def archive(tmp_path, *, card_observations=None, assorted=False):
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
    if assorted:
        prices[SECOND]['name'] += ' в ассортименте'
    indexed = [*prices, *(card_observations or {})]
    progress.record('dixy', STORE, 'dixy_http_store', QUERY, indexed, total=9, complete=True,
                    observed_at=datetime.fromisoformat(STAMP).timestamp(),
                    scope='network_index_then_store_article_prices', sku_prices=prices,
                    sku_card_observations=card_observations)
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
    args.resume_from, args.report = args.report, tmp_path / 'more.json'
    with pytest.raises(ValueError, match='Источник ограничил'):
        await audit.run(args)
    assert len(transports) == 1 and transports[0].http.is_closed
    assert len(calls) == 2 and args.resume_from.read_bytes() == saved and ledger.read_bytes() == original


@pytest.mark.asyncio
async def test_dixy_audit_keeps_an_assorted_address_price_out_of_exact_fields(tmp_path,monkeypatch,audit):
    args,_,prices = archive(tmp_path,assorted=True)
    calls = []

    def handle(request):
        calls.append(str(request.url))
        assert calls==[prices[FIRST]['url']]
        return page(FIRST,prices[FIRST])

    use_mock_transport(audit,monkeypatch,handle)
    result = await audit.run(args)
    saved = json.loads(args.report.read_text())
    assert set(saved['anchors'])=={FIRST,SECOND}
    assert set(saved['observations'])=={FIRST}
    assert result['unresolved_variant_articles']==1
    fields = result['catalog_fields']
    assert fields['price']==fields['exact_name']=={'confirmed':1,'total':1}
    assert result['public_details_pending']==0
    assert (await audit.run(args))['last_run']['requests']==0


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


@pytest.mark.asyncio
async def test_dixy_seeded_audit_reads_only_new_or_changed_anchors(tmp_path, monkeypatch, audit):
    args, ledger, prices = archive(tmp_path)
    urls = {evidence['url']:sku for sku,evidence in prices.items()}
    calls = []

    def handle(request):
        url = str(request.url)
        calls.append(url)
        sku = urls[url]
        return page(sku,prices[sku])

    use_mock_transport(audit, monkeypatch, handle)
    await audit.run(args)
    seed = args.report
    original = seed.read_bytes()
    before = json.loads(original)
    assert set(before['observations']) == {FIRST,SECOND}

    added = '2000001007'
    new_url = f'https://dixy.ru/product/tvorog-{added}/'
    prices[added] = prices[FIRST] | {'id':'91007','name':'Творог новый 450 г','url':new_url}
    urls[new_url] = added
    prices[SECOND]['price_rub'] += 1
    progress = CatalogProgress(args.runtime)
    progress.record('dixy', STORE, 'dixy_http_store', QUERY, prices, total=9, complete=True,
                    observed_at=datetime.fromisoformat(STAMP).timestamp() + 1,
                    scope='network_index_then_store_article_prices', sku_prices=prices)
    extended = ledger.read_bytes()
    args.resume_from, args.report = seed, tmp_path / 'extended.json'
    calls.clear()
    continued = await audit.run(args)
    assert continued['resumed_observations'] == 1
    assert calls == [prices[SECOND]['url'],new_url]
    latest = json.loads(args.report.read_bytes())
    assert latest['observations'][FIRST] == before['observations'][FIRST]
    assert latest['anchors'][SECOND]['price_rub'] == prices[SECOND]['price_rub']
    assert latest['catalog_fields']['exact_name']['confirmed'] == 3
    assert seed.read_bytes() == original and ledger.read_bytes() == extended

    revised_store = STORE | {'address':'Москва, Другая улица, 9'}
    progress.record('dixy', revised_store, 'dixy_http_store', QUERY, prices, total=9, complete=True,
                    observed_at=datetime.fromisoformat(STAMP).timestamp() + 2,
                    scope='network_index_then_store_article_prices', sku_prices=prices)
    args.report = tmp_path / 'other-address.json'
    with pytest.raises(ValueError, match='не подтверждает сохранённые адресные карточки'):
        await audit.run(args)
    assert calls == [prices[SECOND]['url'],new_url] and seed.read_bytes() == original


@pytest.mark.asyncio
async def test_dixy_audit_resumes_gallery_without_rereading_confirmed_card(tmp_path, monkeypatch, audit):
    args, ledger, prices = archive(tmp_path)
    args.max_cards = 1
    before = ledger.read_bytes()
    photo_url = f'https://dixy.ru{PHOTO}'
    back_url = 'https://dixy.ru/upload/iblock/test/back.webp'
    calls = []

    def handle(request):
        url = str(request.url)
        calls.append(url)
        if url == prices[FIRST]['url']:
            return page(FIRST, prices[FIRST], with_photo=True)
        if url == photo_url:
            return httpx.Response(404)
        assert url == back_url
        if calls.count(back_url) == 1:
            raise httpx.ReadTimeout("Temporary gallery failure", request=request)
        return httpx.Response(200, headers={'Content-Type':'image/png'}, content=png())

    use_mock_transport(audit, monkeypatch, handle)
    failed = await audit.run(args)
    saved = json.loads(args.report.read_bytes())
    detail = saved['observations'][FIRST]
    assert failed['last_run']['status'] == 'source_error'
    assert detail['pending_photos'] == [back_url]
    assert failed['catalog_fields']['nutrition']['confirmed'] == 1
    assert calls == [prices[FIRST]['url'], photo_url, back_url]

    resumed = await audit.run(args)
    completed = json.loads(args.report.read_bytes())['observations'][FIRST]
    assert resumed['last_run']['requests'] == 1
    assert calls == [prices[FIRST]['url'], photo_url, back_url, back_url]
    assert 'pending_photos' not in completed and 'pending' not in completed
    assert completed['observed_at'] == detail['observed_at'] and completed['nutrition'] == detail['nutrition']
    assert completed['photo']['state'] == 'working' and ledger.read_bytes() == before

    saved['observations'][FIRST]['pending_photos'] = ['https://unrelated.example/photo.png']
    args.report.write_text(json.dumps(saved), encoding='utf-8')
    with pytest.raises(ValueError, match='расходятся с сохранёнными артикулами'):
        await audit.run(args)
    assert calls == [prices[FIRST]['url'], photo_url, back_url, back_url]


@pytest.fixture
def mixed_field_archive(tmp_path, monkeypatch, audit):
    unpriced = '2000001007'
    other_store = '2000001008'
    wrong_article = '2000001009'
    photo_url = 'https://dixy.ru/upload/iblock/test/bananas.png'

    def card(sku, **changes):
        return {
            'sku': sku, 'exact_name': 'Бананы спелые', 'store_id': STORE['id'],
            'store_address': STORE['address'], 'observed_at': STAMP, 'product_id': str(int(sku) - 2000001000 + 91000),
            'url': f'https://dixy.ru/product/banany-spelye-{sku}/', 'photo_candidates': [photo_url],
            **changes,
        }

    branches = {
        unpriced: card(unpriced),
        other_store: card(other_store, store_address='Москва, Другая улица, 9'),
        wrong_article: card(wrong_article, url='https://dixy.ru/product/banany-spelye-2000001019/'),
    }
    args, ledger, prices = archive(tmp_path, card_observations=branches)
    args.max_cards = 3
    accepted = {prices[sku]['url']: sku for sku in (FIRST, SECOND)}
    unpriced_url = branches[unpriced]['url']
    calls = []

    def handle(request):
        assert request.method == 'GET'
        url = str(request.url)
        calls.append(url)
        if url in accepted:
            return page(accepted[url], prices[accepted[url]])
        if url == unpriced_url:
            return httpx.Response(200, headers={'Content-Type': 'text/html'}, text='<h1>Бананы спелые</h1>')
        assert url == photo_url
        return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=png())

    transports = use_mock_transport(audit, monkeypatch, handle)
    return SimpleNamespace(args=args, ledger=ledger, accepted=accepted, branches=branches, unpriced=unpriced,
                           other_store=other_store, photo_url=photo_url, calls=calls, transports=transports)


@pytest.mark.asyncio
async def test_dixy_audit_verifies_an_unpriced_exact_branch_card_photo(tmp_path, audit, mixed_field_archive):
    sample = mixed_field_archive
    args, ledger, unpriced = sample.args, sample.ledger, sample.unpriced
    original = ledger.read_bytes()
    unpriced_url, photo_url = sample.branches[unpriced]['url'], sample.photo_url
    calls = sample.calls
    result = await audit.run(args)
    assert result['last_run'] == {'status': 'complete_sample', 'requests': 4, 'http_status': None}
    assert len(calls) == 4 and set(calls) == {*sample.accepted, unpriced_url, photo_url}
    assert calls.index(unpriced_url) < calls.index(photo_url)
    report = json.loads(args.report.read_bytes())
    assert set(report['anchors']) == {FIRST, SECOND, unpriced}
    anchored = report['anchors'][unpriced]
    assert anchored.get('price_rub') is None
    assert anchored['title'] == sample.branches[unpriced]['exact_name'] and anchored['address_observed_at'] == STAMP
    entry = report['observations'][unpriced]
    assert entry['status'] == 'variant_unverified' and entry['exact_name'] == anchored['title']
    assert entry['exact_name_source'] == 'address_card' and entry['exact_name_observed_at'] == STAMP
    assert entry['photo']['state'] == 'working' and entry['photo']['url'] == photo_url
    fields = result['catalog_fields']
    assert fields['exact_name'] == {'confirmed': 3, 'total': 3}
    assert fields['price'] == {'confirmed': 2, 'total': 3}
    assert fields['working_photo'] == {'confirmed': 1, 'total': 3}
    assert result['public_details_pending'] == 0

    resumed = await audit.run(args)
    assert resumed['last_run']['requests'] == 0 and len(calls) == 4
    assert resumed['catalog_fields'] == fields
    before_publication = args.report.read_bytes()
    args.publish_to = tmp_path / 'service'
    assert (await audit.run(args))['published'] == 3
    assert (await audit.run(args))['published'] == 0
    assert args.report.read_bytes() == before_publication
    assert len(calls) == 4 and len(sample.transports) == 2
    assert all(transport.http.is_closed for transport in sample.transports)
    assert ledger.read_bytes() == original


@pytest.mark.asyncio
async def test_dixy_catalog_progress_counts_only_fields_of_its_exact_addressed_cards(tmp_path, audit,
                                                                                   mixed_field_archive):
    sample = mixed_field_archive
    source_before = sample.ledger.read_bytes()
    await audit.run(sample.args)
    runtime = tmp_path / 'service'
    runtime.mkdir()
    copyfile(sample.ledger, runtime / sample.ledger.name)
    sample.args.publish_to = runtime
    assert (await audit.run(sample.args))['published'] == 3

    engine = Engine(runtime)
    try:
        async with category_api(engine) as api:
            response = (await api.get('/api/catalog-progress')).raise_for_status().json()
            before, = response['passes']
            fields = before['catalog_field_coverage']
            assert before['unique_products_read'] == 9
            assert fields['assortment'] == {'confirmed': 3, 'total': None, 'total_basis': 'unknown'}
            assert fields['price'] == {'confirmed': 2, 'total': 3}
            assert fields['nutrition'] == {'confirmed': 2, 'total': 3, 'bases': {'100g': 2, '100ml': 0}}
            assert fields['exact_name'] == {'confirmed': 3, 'total': 3}
            assert fields['working_photo'] == {'confirmed': 1, 'total': 3}
            assert fields['availability'] == fields['complete_card'] == {'confirmed': 0, 'total': 3}

            # A global product record for a real indexed hit does not turn the
            # corresponding card from another branch into an addressed card here.
            article = sample.other_store
            card = sample.branches[article]
            anchor = {'product_id': card['product_id'], 'title': card['exact_name'], 'url': card['url']}
            other_label = {
                'identity': {'article': article, 'product_id': anchor['product_id'], 'source_url': anchor['url']},
                'status': 'verified', 'exact_name': anchor['title'], 'observed_at': now(),
                'nutrition': {'basis': '100g', 'kcal': 90, 'protein': 1, 'fat': 0, 'carbs': 20},
            }
            assert DixyProductFields(runtime).publish({article: anchor}, {article: other_label}) == 1
            response = (await api.get('/api/catalog-progress')).raise_for_status().json()
            after, = response['passes']
            assert after['catalog_field_coverage'] == fields
            assert after['unique_products_read'] == 9 and after['full_assortment_verified'] is False

            # A decoded image attributed to different variants does not
            # prove either variant's photo, even when both are addressed.
            report = json.loads(sample.args.report.read_bytes())
            duplicated = report['observations'][FIRST] | {'photo':report['observations'][sample.unpriced]['photo']}
            assert DixyProductFields(runtime).publish({FIRST: report['anchors'][FIRST]}, {FIRST: duplicated}) == 1
            response = (await api.get('/api/catalog-progress')).raise_for_status().json()
            after, = response['passes']
            assert after['catalog_field_coverage'] == fields | {'working_photo':{'confirmed':0, 'total':3}}
    finally:
        await engine.transport.close()
    assert len(sample.calls) == 4 and sample.ledger.read_bytes() == source_before


@pytest.mark.asyncio
async def test_dixy_new_audit_reuses_complete_public_fields_without_republishing_them(tmp_path, audit,
                                                                                   mixed_field_archive):
    sample = mixed_field_archive
    args, unpriced = sample.args, sample.unpriced
    _, anchors, _ = audit.load_sample(args.runtime, args.store, args.query)
    observed_at = now()
    photo = {'state': 'working', 'url': sample.photo_url, 'checked_at': observed_at,
             'mime': 'image/png', 'sha256': 'e' * 64}
    label = {'basis': '100g', 'kcal': 90, 'protein': 1, 'fat': 0, 'carbs': 20}
    observations = {unpriced: {'status': 'verified', 'observed_at': observed_at, 'nutrition': label,
                               'identity': audit.identity(unpriced, anchors[unpriced]),
                               'exact_name': anchors[unpriced]['title'], 'photo': photo}}
    assert DixyProductFields(args.runtime).publish(anchors, observations) == 1
    field_store = DixyProductFields(args.runtime).path
    before = field_store.read_bytes()
    args.reuse_verified = True
    summary = await audit.run(args)
    assert summary['reused_fields'] == 1 and summary['last_run']['requests'] == 2
    assert summary['public_details_pending'] == 0
    assert summary['catalog_fields']['nutrition']['confirmed'] == 3
    assert summary['catalog_fields']['working_photo']['confirmed'] == 1
    report = json.loads(args.report.read_bytes())
    reused = report['reused_fields'][unpriced]
    assert set(report['observations']) == {FIRST, SECOND}
    assert reused['nutrition_observed_at'] == reused['photo']['checked_at'] == observed_at
    assert set(sample.calls) == sample.accepted.keys() and field_store.read_bytes() == before
    args.publish_to = tmp_path / 'service'
    assert (await audit.run(args))['published'] == 2


@pytest.mark.parametrize('new_label, confirmed', [({'basis':'100g','kcal':90},1), ({'basis':'100g','kcal':72},0),
                                                   ({'basis':'100ml','kcal':90},0), ({'basis':'100g','fiber':3},0),
                                                   ({'basis':'100g','kcal':90,'ranges':{'fat':[0,2]}},0)])
def test_dixy_new_partial_branch_label_controls_older_complete_label(tmp_path, new_label, confirmed):
    read_at = datetime.now(timezone.utc)
    observed_at = (read_at - timedelta(seconds=2)).isoformat()
    saved_at = (read_at - timedelta(seconds=5)).isoformat()
    title, url = 'Бананы спелые', f'https://dixy.ru/product/banany-spelye-{FIRST}/'
    anchor = {'title': title, 'product_id': '91001', 'url': url}
    label = {'basis': '100g', 'kcal': 90, 'protein': 1, 'fat': 0, 'carbs': 20}
    card = {'sku': FIRST, 'exact_name': title, 'product_id': '91001', 'url': url, 'nutrition': new_label,
            'observed_at': observed_at, 'store_id': STORE['id'], 'store_address': STORE['address']}
    row = {'source': 'dixy', 'scope': 'network_index_then_store_article_prices', 'store': STORE,
           'channel': 'dixy_http_store', 'key': 'exact_pass', 'ids': [FIRST], 'sku_card_observations': {FIRST: card}}
    observed = {'identity': {'article': FIRST, 'product_id': '91001', 'source_url': url}, 'status': 'verified',
                'exact_name': title, 'observed_at': saved_at, 'nutrition': label}
    assert DixyProductFields(tmp_path).publish({FIRST: anchor}, {FIRST: observed}) == 1
    fields = pass_field_coverage(tmp_path, [row], read_at.timestamp())['exact_pass']
    assert fields['nutrition']['confirmed'] == confirmed
    address = {'address_nutrition': new_label, 'address_observed_at': observed_at}
    saved = (Nutrition(**label), saved_at)
    assert exact_nutrition(address, saved, read_at.timestamp()) == ((label, saved_at) if confirmed
                                                                  else (new_label, observed_at))


@pytest.mark.parametrize('price_age, expected', [(10,'card'),(5,'neither'),(2,'price')])
@pytest.mark.asyncio
async def test_dixy_progress_uses_only_the_latest_addressed_variant(tmp_path, price_age, expected):
    clock = datetime.now(timezone.utc)
    observed_at = (clock - timedelta(seconds=5)).isoformat()
    price_at = (clock - timedelta(seconds=price_age)).isoformat()
    old_title, new_title = 'Творог тестовый 450 г', 'Творог тестовый 350 г'
    url = f'https://dixy.ru/product/tvorog-test-{FIRST}/'
    price = {'id':'91001', 'name':old_title, 'url':url, 'observed_at':price_at, 'price_rub':100,
             'sales_channel':'direct', 'price_context_method':'dixy_http_address_card',
             'price_basis':'package', 'price_audience':'public'}
    card = {'sku':FIRST, 'exact_name':new_title, 'product_id':'91001', 'url':url, 'observed_at':observed_at,
            'store_id':STORE['id'], 'store_address':STORE['address']}
    progress = CatalogProgress(tmp_path)
    progress.record('dixy',STORE,'dixy_http_store',QUERY,[FIRST],total=1,complete=True,
                    observed_at=clock.timestamp(),scope='network_index_then_store_article_prices',
                    sku_prices={FIRST:price}, sku_card_observations={FIRST:card})
    label = {'basis':'100g','kcal':100,'protein':16,'fat':3,'carbs':3}
    audited = {'identity':{'article':FIRST,'product_id':'91001','source_url':url}, 'status':'verified',
               'exact_name':old_title, 'observed_at':price_at, 'nutrition':label}
    assert DixyProductFields(tmp_path).publish({FIRST:{'product_id':'91001','title':old_title,'url':url}},
                                              {FIRST:audited}) == 1
    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            response = (await api.get('/api/catalog-progress',params={'dixy_store_id':STORE['id']})).raise_for_status().json()
    finally:
        await engine.transport.close()
    row, = response['passes']
    fields = row['catalog_field_coverage']
    assert row['sku_price_observations']['with_saved_price_evidence'] == 1
    assert fields['exact_name']['confirmed'] == (expected != 'neither')
    assert fields['price']['confirmed'] == fields['nutrition']['confirmed'] == (expected == 'price')
    raw = {'source':'dixy', 'id':STORE['id'], 'store':STORE, 'scope':'network_index_then_store_article_prices',
           'channel':'dixy_http_store', 'ids':[FIRST], 'sku_prices':{FIRST:price}, 'sku_card_observations':{FIRST:card}}
    anchor = address_field_anchors(raw).get(FIRST)
    if expected == 'card':
        assert anchor['title'] == new_title and 'price_observed_at' not in anchor
