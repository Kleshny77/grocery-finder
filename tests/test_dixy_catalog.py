import asyncio
import time
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo
import httpx
import pytest
from tests.retail_requests import retail_search_request
from grocery.dixy import Dixy,index_page,matches_article,article_failure
from grocery.dixy_native import DixyNative
from grocery.models import SourceResult,Store
from grocery.engine import Engine
from grocery.continuation import ContinueRequest,more,retry_prices
from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import CatalogQueue
from grocery.eda import MultiCatalog
from grocery.budget import Budget,BudgetExceeded,current_budget
from grocery.transport import NetworkBlocked

ADDRESS='Москва, Тестовая, д. 1'
def candidates(start=0):
    return [{'id':str(i),'name':f'Творог марка {i} 200г','price':'0.0','available':True} for i in range(100+start,110+start)]

def row(i,address=ADDRESS):
    return {'id':str(i+10000),'title':f'Творог марка {i} 200г','url':f'/product/curd-{i}/',
            'priceSimple':'79.99','canBuy':True,'symbol':'шт','store':{'storeAddress':address}}


def connect(monkeypatch,mode=None,*,failed_article=None):
    calls=[]
    def handler(req):
        calls.append(req)
        if req.url.host=='sort.diginetica.net':
            start=int(req.url.params['offset'])
            if (mode=='index_rate_limit' and start==10) or (mode=='repair' and start==20):
                return httpx.Response(429,text='test-private-upstream-message')
            total = 31 if mode=='changed_total' and start==10 else 30
            items=candidates(start)[:min(int(req.url.params['size']), max(0,total-start))]
            if mode=='off_query':
                for item in items:
                    if item['id'] in {'108','118'}:
                        item['name'] = 'Кефир 200 мл'
            if mode=='changed_boundary' and start==7:
                items[0]={'id':'200','name':'Творог марка 200 200г'}
            return httpx.Response(200,json={'products':items,'totalHits':total})
        if req.url.path=='/':return httpx.Response(200)
        if req.url.path=='/ajax/stores-json.php':return httpx.Response(200,json=[])
        if req.method=='POST':
            q=parse_qs(req.content.decode())
            if q['action']==['getSelfPoints']:
                return httpx.Response(200,json=[{'id':'1','geometry':{'coordinates':[55.8084,37.7601]},
                    'properties':{'balloonContentBody':ADDRESS}}])
            assert q['action']==['saveStore'] and q['store_id']==['1']
            assert 'cookie' not in req.headers
            if mode=='store_unavailable':
                return httpx.Response(503,text='test-private-upstream-message')
            return httpx.Response(200,text=' ',headers={'Set-Cookie':'selected=1; Path=/'})
        assert req.headers['cookie']=='selected=1'
        i=int(req.url.params['searchQuery'])
        if i==failed_article:
            if mode=='article_timeout':
                raise httpx.ReadTimeout('test-private-upstream-message',request=req)
            if mode=='article_schema':
                return httpx.Response(200,json={'products':[[]]})
        if (mode=='budget' and i==102) or (mode=='weighted_budget' and i==101):
            raise BudgetExceeded()
        if mode=='no_address_cards' or mode=='missing' and i==102:
            return httpx.Response(200,json={'query':str(i),'hasCategories':True,'template':'suggestions'})
        wrong_address = mode=='wrong_store' or (mode=='repair' and i==101)
        product = row(i if mode!='wrong_article' else 999,'Другой адрес' if wrong_address else ADDRESS)
        if mode=='off_query' and i in {108,118}:
            product.update(title='Кефир 200 мл', priceSimple='55.49')
        if mode=='all_hidden' or mode=='hidden_price' and i==102:
            product['hidePrice'] = True
        if mode=='conflicting_article' and i==102:
            product['xml_id'] = '999'
        if mode=='weighted_budget':
            product.update(symbol='кг', realSymbol='кг', ratio=0.7, recQuantum='0.7', section_id='39')
        if mode=='category_membership':
            product['section_id'] = '39' if i == 102 else '0' if i == 103 else '12'
            product['section'] = 'Фрукты' if i == 102 else 'Творог'
            if i == 102:
                product.update(symbol='кг', realSymbol='кг', ratio=0.7, realRatio=0.7,
                               recQuantum='0.7', canBuy=False)
            if i == 103:
                product['canBuy'] = 'true'
            if i == 112:
                product['store']['storeAddress'] = 'Другой адрес'
        products = [product, dict(product, priceSimple='199.99')] if mode=='conflicting_prices' and i==102 else [product]
        return httpx.Response(200,json={'products':products})
    monkeypatch.setattr(Dixy,'_client',lambda self:httpx.AsyncClient(base_url='https://dixy.ru',transport=httpx.MockTransport(handler)))
    return calls


@pytest.mark.asyncio
async def test_all_index_articles_are_read_with_real_prices_and_pagination(monkeypatch):
    calls=connect(monkeypatch)
    r=await Dixy(None).search(retail_search_request(query='творог',per_source_limit=10))
    assert len(r.offers)==10 and all(o.price_rub==79.99 and o.store_context_verified for o in r.offers)
    p=r.browser_evidence['pagination'][0]
    assert p['next_offset']==10 and p['total_index_hits']==30 and p['unresolved_product_ids']==[]
    assert not any('listing-json' in str(c.url) for c in calls)
    assert all(o.stock is None for o in r.offers)
    assert {o.metrics['catalog_read']['network_index_article'] for o in r.offers} == set(p['product_ids'])


@pytest.mark.parametrize('mode',['no_address_cards','all_hidden',None])
@pytest.mark.asyncio
async def test_dixy_search_and_journal_distinguish_index_from_address_cards(tmp_path,monkeypatch,mode):
    from grocery.coverage_journal import load_journal

    connect(monkeypatch,mode)
    engine = Engine(tmp_path)
    engine.providers['dixy'] = Dixy(engine.transport)
    request = retail_search_request(query='творог',sources=['dixy'],dixy_store_id='1',location={
        'latitude':55.8084,'longitude':37.7601,'radius_m':100})
    try:
        result = await engine.search(request)
    finally:
        await engine.transport.close()
    source = next(row for row in result['sources'] if row['source']=='dixy')
    check, = source['branch_checks']
    page, = source['browser_evidence']['pagination']
    journal = load_journal(tmp_path/'coverage-observations.json')['branches']['dixy:1']
    assert len(page['product_ids'])==10 and page['next_offset']==10
    assert source['catalog_received'] is (mode!='no_address_cards')
    if mode is None:
        assert check['state']=='prices_observed'
        assert journal['last_catalog_read']['state']=='offers'
        assert journal['last_price_example']['price_rub']==79.99
    else:
        assert check['state']==source['readiness']==journal['last_attempt']['state']=='prices_unverified'
        assert 'last_catalog_read' not in journal and 'last_price_example' not in journal
        assert len(page['dixy_card_observations'])==(10 if mode=='all_hidden' else 0)
        assert all(card['price_gap']=='price_hidden' for card in page['dixy_card_observations'].values())
        assert source['readiness_label'].startswith('Адресные карточки' if mode=='all_hidden' else 'Индекс сети')
        gap = next(row for row in result['comparison_gaps']['sources'] if row['source']=='dixy')
        assert gap['branches'][0]['state']=='prices_unverified'


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['selected','wrong_address','unknown','duplicate_address','access_pause'])
async def test_http_exact_dixy_store_uses_only_the_official_requested_context(tmp_path, monkeypatch, case):
    requested = '1604' if case != 'unknown' else '91604'
    address = 'Москва, Чистопрудный бульвар, д. 1А'
    other_address = 'Москва, ул. Покровка, д. 17 стр. 1'
    calls = []

    def store(store_id, location, title):
        return {'id': store_id, 'geometry': {'coordinates': location}, 'properties': {'balloonContentBody': title}}

    def handler(request):
        if request.url.host == 'sort.diginetica.net':
            calls.append('index')
            return httpx.Response(200, json={'products': candidates()[:2], 'totalHits': 2})
        if request.url.path == '/':
            return httpx.Response(200)
        if request.url.path == '/ajax/stores-json.php':
            listed = [store('1604', [55.764613, 37.639899], address),
                      store('1291', [55.759482, 37.646003], other_address)]
            if case == 'duplicate_address':
                listed.append(store('2222', [55.60, 37.44], address))
            return httpx.Response(200, json=listed)
        if request.method == 'POST':
            fields = parse_qs(request.content.decode())
            if fields['action'] == ['getSelfPoints']:
                return httpx.Response(200, json=[])
            assert fields['action'] == ['saveStore'] and fields['store_id'] == ['1604']
            calls.append('select1604')
            return httpx.Response(200)
        sku = request.url.params['searchQuery']
        calls.append(sku)
        if case == 'access_pause' and sku == '101':
            return httpx.Response(200, headers={'Retry-After':'1500'}, json={'products':[row(101,address)]})
        return httpx.Response(200,json={'products':[row(int(sku), other_address if case=='wrong_address' else address)]})

    monkeypatch.setattr(Dixy,'_client',lambda self:httpx.AsyncClient(base_url='https://dixy.ru',transport=httpx.MockTransport(handler)))
    queue = CatalogQueue(tmp_path)
    req = retail_search_request(query='творог', sources=['dixy'], dixy_store_id=requested, location={
        'latitude':55.7605, 'longitude':37.645, 'radius_m':2000,
    })
    result = await Dixy(SimpleNamespace(runtime=tmp_path)).search(req)
    if case in {'unknown','duplicate_address'}:
        assert not calls and not result.offers and result.error_code == 'store_context_unverified'
        return
    assert calls == ['index','select1604','100','101']
    assert [store.id for store in result.stores] == ['1604']
    page, = result.browser_evidence['pagination']
    if case == 'wrong_address':
        assert not result.offers and not result.catalog_price_evidence
        assert page['unresolved_reasons'] == {'100':'store_context_unverified','101':'store_context_unverified'}
    else:
        checked = ['100'] if case == 'access_pause' else ['100','101']
        assert page['product_ids'] == checked
        assert set(page['dixy_card_observations']) == set(checked)
        assert all(offer.store.id == '1604' and offer.store_context_verified for offer in result.offers)
    if case == 'access_pause':
        assert page['next_offset'] == 1 and page['read_failure']['code'] == 'rate_limited'
        assert queue.source_retry_after('dixy') > time.time() + 1400
        retry = await Dixy(SimpleNamespace(runtime=tmp_path)).search(req)
        assert retry.error_code == 'backoff' and calls == ['index','select1604','100','101']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['wrong_article','wrong_store','missing','budget','hidden_price','conflicting_prices','conflicting_article','weighted_budget'])
async def test_unconfirmed_rows_and_budget_keep_honest_partial_page(monkeypatch,mode):
    connect(monkeypatch,mode);r=await Dixy(None).search(retail_search_request(query='творог',per_source_limit=10))
    p=r.browser_evidence['pagination'][0]
    if mode=='wrong_article':assert r.offers==[] and len(p['unresolved_product_ids'])==10
    if mode=='wrong_store':
        assert not any(o.store_context_verified for o in r.offers)
        assert p['unresolved_product_ids']==[str(i) for i in range(100,110)]
    if mode in {'missing','hidden_price','conflicting_prices','conflicting_article'}:
        assert len(r.offers)==9 and p['unresolved_product_ids']==['102'] and p['stop_reason'] is None
    if mode=='budget':assert len(r.offers)==2 and p['next_offset']==2 and p['stop_reason']=='request_budget'
    if mode=='weighted_budget':
        assert not r.offers and r.status == 'partial'
        assert p['next_offset'] == 1 and p['sku_categories'] == {'100':['39']}
        assert 'Филиалы с частично прочитанной выдачей: 1' in r.message
    expected = {
        'wrong_article':'other_articles_for_selected_store', 'wrong_store':'store_context_unverified',
        'missing':'empty_article_response', 'hidden_price':'price_hidden', 'conflicting_prices':'ambiguous_card',
        'conflicting_article':'article_identity_conflict', 'weighted_budget':'weighted_price_unverified',
    }
    assert set(p['unresolved_reasons']) == set(p['unresolved_product_ids'])
    assert set(p['unresolved_reasons'].values()) == ({expected[mode]} if mode in expected else set())


@pytest.mark.parametrize(('products','reason'),[
    ([], 'empty_article_response'),
    ([row(999)], 'other_articles_for_selected_store'),
    ([row(999,'Другой адрес')], 'suggestions_store_context_unverified'),
    ([dict(row(999),store=['unexpected'])], 'suggestions_store_context_unverified'),
    ([dict(row(999),store={'storeAddress':{'unexpected':'address'}})], 'suggestions_store_context_unverified'),
    ([dict(row(999),url='https://other.example/product/curd-999/')], 'suggestions_store_context_unverified'),
    ([dict(row(999),xml_id='different')], 'suggestions_store_context_unverified'),
    ([dict(row(100),title='Творог другая фасовка 400г')], 'variant_mismatch'),
    ([dict(row(100),xml_id='999')], 'article_identity_conflict'),
])
def test_new_article_responses_distinguish_missing_context_from_other_store_products(products,reason):
    store=Store(id='1',name='Дикси',address=ADDRESS)
    candidate={'id':'100','name':'Творог марка 100 200г'}
    assert article_failure(products,[],candidate,store)==reason


@pytest.mark.parametrize('raw_store',[None,'unexpected',['unexpected'],{'storeAddress':['unexpected']}])
def test_nonstandard_store_field_cannot_verify_a_price_or_category(raw_store):
    store=Store(id='1',name='Дикси',address=ADDRESS)
    candidate={'id':'100','name':'Творог марка 100 200г'}
    product=dict(row(100),store=raw_store,section_id='12',_network_article='100',
                 _observed_at='2026-12-03T13:00:00Z',_evidence='https://dixy.ru/ajax/json.php')
    assert article_failure([product],[product],candidate,store)=='store_context_unverified'
    offers,wrong,_,unresolved,categories,evidence=Dixy.article_page_offers(
        store,retail_search_request(query='творог'),[product],['100'])
    assert wrong==1 and not any(offer.store_context_verified for offer in offers)
    assert unresolved==['100'] and categories=={} and evidence==[]


@pytest.mark.asyncio
async def test_continuation_adds_same_branch_page_without_relabeling_old_time(tmp_path,monkeypatch):
    connect(monkeypatch);e=Engine(tmp_path);req=retail_search_request(query='творог',per_source_limit=10)
    try:
        first=await Dixy(e.transport).search(req);sid=e._save_snapshot(req,[first]);stamp=first.offers[0].observed_at
        result=await more(e,sid,ContinueRequest(source='dixy',store_id='1'))
        assert result['continuation']['pages_read']==1
        snap=e._get_snapshot(sid);assert len(snap.results[0].offers)==20
        assert snap.results[0].offers[0].observed_at==stamp
        recorded=e.coverage_journal.data['branches']['dixy:1']['last_price_example']
        assert recorded['id'] in {o.id for o in snap.results[0].offers[10:]}
        assert recorded['observed_at'] >= stamp
    finally:await e.transport.close()


@pytest.mark.asyncio
async def test_addressed_prices_outside_query_are_kept_in_history_but_not_in_results_or_events(tmp_path, monkeypatch):
    connect(monkeypatch, 'off_query')
    engine = Engine(tmp_path)

    async def no_promotions(request):
        return SourceResult(source='dixy',status='partial')

    engine.providers['dixy'] = MultiCatalog('dixy',Dixy(engine.transport),None,SimpleNamespace(search=no_promotions))
    req = retail_search_request(query='творог',per_source_limit=10)
    try:
        first = await engine.run_source('dixy',req)
        assert [o.id for o in first.catalog_price_evidence] == ['10108']
        assert 'catalog_price_evidence' not in first.model_dump()
        assert '10108' not in {o.id for o in first.offers}
        with engine.price_history.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM prices WHERE price=55.49').fetchone()[0] == 1

        sid = engine._save_snapshot(req,[first])
        result = await more(engine,sid,ContinueRequest(source='dixy',store_id='1'))
        assert result['continuation']['pages_read'] == 1
        assert {'10108','10118'}.isdisjoint(o.id for o in engine._get_snapshot(sid).results[0].offers)
        with engine.price_history.connect() as db:
            assert db.execute('SELECT COUNT(DISTINCT identity) FROM prices WHERE price=55.49').fetchone()[0] == 2
        batches = engine.catalog_queue.batches()
        initial, following = [batch['depth']['sku_prices'] for batch in batches]
        first_proof = initial['108']
        assert first_proof['id'] == '10108' and first_proof['price_rub'] == 55.49
        assert first_proof['observed_at'] == first.catalog_price_evidence[0].observed_at
        assert following['118']['id'] == '10118' and following['118']['price_rub'] == 55.49
        assert len(initial) == len(following) == 10
        assert 'sku_prices' not in result['continuation']['cursor']
        progress, = CatalogProgress(tmp_path).rows()
        assert progress['sku_price_observations'] == {
            'with_saved_price_evidence':20, 'without_saved_price_evidence':0,
        }
        assert 'sku_prices' not in progress and not progress['full_assortment_verified']
        event_offers = [offer for batch in batches for offer in batch['offers']]
        assert event_offers and {'10108','10118'}.isdisjoint(offer['id'] for offer in event_offers)
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_index_categories_survive_without_a_usable_price_across_pages(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    connect(monkeypatch, 'category_membership')
    engine = Engine(tmp_path)
    request = retail_search_request(query='творог',per_source_limit=10)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    try:
        first = await Dixy(engine.transport).search(request)
        page, = first.browser_evidence['pagination']
        assert page['sku_categories']['102'] == ['39']
        assert page['unresolved_reasons']['102'] == 'weighted_price_unverified'
        assert '102' not in {o.metrics['catalog_read']['network_index_article']
                             for o in (*first.offers, *first.catalog_price_evidence)}
        cards = page['dixy_card_observations']
        weighted = cards['102']
        assert weighted['exact_name'] == row(102)['title']
        assert weighted['category_id'] == '39'
        assert weighted['category_name'] == 'Фрукты'
        assert weighted['website_buyable'] is False
        assert weighted['order_step'] == {'quantity':0.7,'unit':'kg'}
        assert datetime.fromisoformat(weighted['observed_at']).tzinfo is not None
        assert not {'price', 'price_rub', 'price_basis', 'quantity', 'stock'} & weighted.keys()
        assert cards['100']['website_buyable'] is True
        assert cards['103'].get('website_buyable') is None
        assert 'category_name' not in cards['103']

        sid = engine._save_snapshot(request,[first])
        await more(engine,sid,ContinueRequest(source='dixy',store_id='1'))
        batches = {batch['depth']['offset']:batch['depth'] for batch in engine.catalog_queue.batches()}
        assert batches[0]['sku_card_observations']['102'] == weighted
        assert batches[0]['sku_price_gaps']['102'] == 'weighted_price_unverified'
        assert '102' not in batches[0]['sku_prices']
        assert '112' not in batches[10]['sku_card_observations']
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            response = await client.get('/api/catalog-progress?dixy_store_id=1')
        assert response.status_code == 200
        result = response.json()
        branch, = result['dixy_branch_coverage']
        assert {category['category_id']:category['category_name'] for category in branch['published_categories']} == {
            '12':'Творог', '39':'Фрукты',
        }
        progress, = result['passes']
        assert progress['scope'] == 'network_index_then_store_article_prices'
        assert progress['unique_products_read'] == 20
        assert progress['categories'] == [
            {'category_id':'12','observed_unique_skus':17,'expected_skus':None},
            {'category_id':'39','observed_unique_skus':1,'expected_skus':None},
        ]
        assert progress['sku_category_observations'] == {
            'skus_with_category':18,'skus_without_category_in_feed':1,
            'skus_without_category_record':1,'skus_in_multiple_categories':0,'category_tree_verified':False,
        }
        assert progress['sku_price_observations'] == {
            'with_saved_price_evidence':18, 'without_saved_price_evidence':2,
        }
        assert progress['dixy_card_observations'] == {
            'exact_cards':19, 'website_buyable':17, 'website_not_buyable':1,
            'website_buyability_unknown':2, 'with_order_step':1, 'with_complete_nutrition':0,
            'with_photo_candidate':0, 'physical_stock_verified':False,
        }
        assert not progress['full_assortment_verified']
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


def test_dixy_depth_distinguishes_legacy_rows_from_numeric_price_evidence(tmp_path):
    progress = CatalogProgress(tmp_path)
    scope = {'source':'dixy','store':{'id':'1','address':ADDRESS},'channel':'dixy_http_store',
             'query':'творог','total':2,'scope':'network_index_then_store_article_prices'}
    progress.record(**scope,ids=['100'],offset=0,next_offset=1)
    progress.record(**scope,ids=['101'],offset=1,complete=True,
                    sku_prices={'101':{'price_rub':79.99,'price_basis':'package'}})
    row, = progress.rows()
    assert row['complete'] and not row['full_assortment_verified']
    assert row['sku_price_observations'] == {
        'with_saved_price_evidence':1,'without_saved_price_evidence':1,
    }


@pytest.mark.asyncio
async def test_http_dixy_continues_immediately_after_a_saved_budget_checkpoint(tmp_path, monkeypatch):
    connect(monkeypatch, 'budget')
    engine = Engine(tmp_path)
    req = retail_search_request(query='творог',per_source_limit=10)
    try:
        first = await Dixy(engine.transport).search(req)
        sid = engine._save_snapshot(req, [first])
        cursor = first.browser_evidence['pagination'][0]
        saved = engine.catalog_queue.current(req,cursor)
        assert saved['state']['next_offset'] == 2 and saved['state']['stop_reason'] == 'request_budget'
        assert saved['status'] == 'pending' and saved['retry_after'] == 0 and saved['last_error'] is None
        assert engine.catalog_queue.next()['id'] == saved['id']

        calls = connect(monkeypatch)
        result = await more(engine,sid,ContinueRequest(source='dixy',store_id='1'))
        assert result['continuation']['cursor']['next_offset'] == 12
        assert [int(r.url.params['offset']) for r in calls if r.url.host=='sort.diginetica.net'] == [0,2]
        for expected in (22,None):
            result = await more(engine,sid,ContinueRequest(source='dixy',store_id='1'))
            assert result['continuation']['cursor']['next_offset'] == expected

        finished = engine.catalog_queue.current(req,cursor)
        assert finished['status'] == 'complete' and len(finished['seen_ids']) == 30
        assert len(engine._get_snapshot(sid).results[0].offers) == 30
        progress, = CatalogProgress(tmp_path).rows()
        assert progress['unique_products_read'] == 30 and progress['complete']
        assert not progress['full_assortment_verified']
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('mode','successful_articles','diagnostic'),[
    ('article_timeout',0,{'stage':'article','code':'timeout'}),
    ('article_schema',3,{'stage':'article','code':'schema_changed'}),
    ('store_unavailable',0,{'stage':'store_selection','code':'temporary','http_status':503}),
    ('index_rate_limit',0,{'stage':'index','code':'rate_limited','http_status':429}),
])
async def test_dixy_queue_pauses_at_unread_article_and_persists_safe_cause(tmp_path, monkeypatch, mode,
                                                                       successful_articles, diagnostic):
    from fastapi import FastAPI
    from grocery.catalog_queue import CatalogQueue, CURSOR_FAILURE_COOLDOWN
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    # This test resumes within a day. A separate test checks the midnight restart.
    moscow_noon = datetime.now(ZoneInfo('Europe/Moscow')).replace(hour=12,minute=0,second=0,microsecond=0).timestamp()
    started = time.monotonic()
    monkeypatch.setattr(time,'time',lambda:moscow_noon+(time.monotonic()-started))
    connect(monkeypatch)
    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    req = retail_search_request(query='творог',per_source_limit=10)
    failed_article = 110 + successful_articles
    try:
        first = await Dixy(engine.transport).search(req)
        engine._save_snapshot(req,[first])
        cursor, = engine.catalog_queue.rows()
        attempts = connect(monkeypatch,mode,failed_article=failed_article)
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            async def submit():
                body = {'queue_id':cursor['id'],'max_pages':1,'max_requests':20,'budget_seconds':25}
                state = (await client.post('/api/catalog-queue/continue',json=body)).raise_for_status().json()
                job_id = state['job_id']
                while state.get('status')=='running':
                    state = (await client.get('/api/catalog-queue/jobs/'+job_id)).raise_for_status().json()
                return job_id, state

            job_id, state = await submit()
            got = (await client.get('/api/catalog-progress')).raise_for_status().json()
            visible, = got['pending_reads']
            assert visible['last_stop_reason'] == diagnostic['code']
            assert visible['last_read_failure'] == diagnostic
            assert visible['next_position'] == 10 + successful_articles
            assert 'test-private-upstream-message' not in str(got)
            assert 'test-private-upstream-message' not in str(state)

            saved = CatalogQueue(tmp_path).get(cursor['id'])
            assert saved['status']=='paused' and saved['state']['read_failure']==diagnostic
            assert saved['retry_after'] - saved['last_attempt'] == CURSOR_FAILURE_COOLDOWN
            assert len(saved['seen_ids']) == 10 + successful_articles
            assert str(failed_article) not in saved['seen_ids'] + saved['unresolved_ids']
            assert all(row['store']['id']=='1' for row in got['passes'])

            recovered = SearchJobs(engine.search, storage_path=tmp_path/'cursor-jobs.sqlite3')
            try:
                assert await recovered.poll(job_id,wait_seconds=0) == state
            finally:
                await recovered.close()
            calls_before = len(attempts)
            _, backoff = await submit()
            assert backoff['status']=='backoff' and len(attempts)==calls_before

            real_time = time.time
            with monkeypatch.context() as elapsed:
                elapsed.setattr(time,'time',lambda:real_time() + CURSOR_FAILURE_COOLDOWN + 1)
                new_calls = connect(elapsed)
                await submit()
            first_article = next(call.url.params['searchQuery'] for call in new_calls
                                 if call.url.path=='/ajax/json.php')
            assert first_article == str(failed_article)
            fresh = CatalogQueue(tmp_path).get(cursor['id'])
            assert fresh['status']=='pending' and not fresh['state'].get('read_failure')
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('mode','last_offset','next_total'), [('changed_boundary',7,None), ('changed_total',10,31)])
async def test_http_dixy_restarts_before_reading_prices_from_a_changed_index(tmp_path, monkeypatch, mode, last_offset, next_total):
    calls = connect(monkeypatch, mode)
    engine = Engine(tmp_path)
    req = retail_search_request(query='творог',per_source_limit=10)
    try:
        first = await Dixy(engine.transport).search(req)
        sid = engine._save_snapshot(req, [first])
        old_cursor = first.browser_evidence['pagination'][0]
        ledger = CatalogProgress(tmp_path)
        prior, = ledger.rows()
        result = await more(engine, sid, ContinueRequest(source='dixy',store_id='1'))
        assert result['status'] == 'index_restarted' and result['next_position'] == 0
        assert int(calls[-1].url.params['offset']) == last_offset
        saved = engine.catalog_queue.current(req, old_cursor)
        assert saved['state']['next_offset'] == 0 and not saved['seen_ids']
        assert saved['state']['total_index_hits'] == next_total
        progress, = ledger.rows()
        assert progress['unique_products_read'] == 0 and not progress['fresh']
        assert not progress['full_assortment_verified']
        previous = progress['previous_pass']
        assert previous['historical'] is True and previous['full_assortment_verified'] is False
        assert previous['observed_at'] == prior['last_observed_at']
        assert previous['index_candidates_read'] == prior['unique_products_read'] == 10
        assert previous['search_index_total'] == prior['total'] == 30
        assert previous['catalog_field_coverage'] == prior['catalog_field_coverage']

        ledger.record('dixy',progress['store'],progress['channel'],progress['query'],['new'],
                      next_offset=1,total=next_total,scope=prior['scope'])
        following, = CatalogProgress(tmp_path).rows()
        assert following['unique_products_read'] == 1
        assert following['previous_pass'] == previous
        assert len(engine._get_snapshot(sid).results[0].offers) == len(first.offers)
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_http_dixy_does_not_finish_todays_index_on_yesterdays_tail(tmp_path, monkeypatch):
    calls = connect(monkeypatch)
    engine = Engine(tmp_path)
    req = retail_search_request(query='творог',per_source_limit=10)
    try:
        first = await Dixy(engine.transport).search(req)
        cursor = first.browser_evidence['pagination'][0]
        cursor['read_at'] = time.time() - 86400
        sid = engine._save_snapshot(req, [first])
        calls.clear()
        result = await more(engine, sid, ContinueRequest(source='dixy',store_id='1'))
        reads = [int(call.url.params['offset']) for call in calls if call.url.host=='sort.diginetica.net']
        assert reads == [0]
        assert result['continuation']['cursor']['next_offset'] == 10
        assert engine.catalog_queue.current(req, cursor)['unique_products_read'] == 10
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_http_dixy_only_retries_unresolved_articles_and_keeps_catalog_cursor(tmp_path, monkeypatch):
    from sqlite3 import OperationalError
    from grocery.catalog_queue import CatalogQueue

    calls = connect(monkeypatch, 'missing')
    engine = Engine(tmp_path)
    req = retail_search_request(query='творог',per_source_limit=10)
    store = Store(id='1',name='Дикси',address=ADDRESS,latitude=55.8084,longitude=37.7601)
    state = {'source':'dixy','store':store.model_dump(),'sales_channel':'dixy_http_store',
             'query':req.query,'offset':0,'next_offset':2,'limit':10,'total_index_hits':3,
             'product_ids':['100','102'],'unresolved_product_ids':['100','102'],
             'unresolved_reasons':{'100':'numeric_price_missing','102':'variant_mismatch'}}
    engine.catalog_queue.record(req,state)
    row = engine.catalog_queue.record(req,{**state,'offset':2,'next_offset':None,
        'product_ids':['110'],'unresolved_product_ids':['110'],
        'unresolved_reasons':{'110':'price_hidden'}},advance=True)
    assert row['unresolved_reasons'] == {
        '100':'numeric_price_missing','102':'variant_mismatch','110':'price_hidden',
    }
    before, = CatalogProgress(tmp_path).rows()
    try:
        def interrupted_projection(*args, **kwargs):
            raise OperationalError('test interruption before applying the price')

        with monkeypatch.context() as interrupted:
            interrupted.setattr(CatalogProgress,'record_price_evidence',interrupted_projection)
            result = await retry_prices(engine,row['id'],45)
        restarted = CatalogQueue(tmp_path)
        batch, = restarted.batches(pending='depth')
        assert batch['depth']['price_evidence_only']
        assert batch['depth']['sku_prices']['100']['price_rub'] == 79.99
        restarted.project_depth()
        restarted.project_depth()
        assert restarted.batches(pending='depth') == []
        searched = [call.url.params['searchQuery'] for call in calls if call.url.path=='/ajax/json.php']
        assert searched == ['100','102']
        assert (result['checked'],result['confirmed'],result['remaining']) == (2,1,2)
        assert result['reasons'] == {'empty_article_response':1}
        assert result['new_index_position'] == 10
        saved = engine.catalog_queue.get(row['id'])
        assert saved['state']['next_offset'] is None and saved['unresolved_ids'] == ['102','110']
        assert saved['unresolved_reasons'] == {'102':'empty_article_response','110':'price_hidden'}
        assert saved['pages_read'] == row['pages_read'] and saved['last_attempt'] == row['last_attempt']
        from fastapi import FastAPI
        from grocery.jobs import SearchJobs
        from grocery.shopping_api import install

        app = FastAPI()
        jobs = SearchJobs(engine.search)
        install(app,engine,jobs)
        try:
            async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
                response = await client.get('/api/catalog-progress')
            pending, = response.json()['pending_reads']
            assert pending['unresolved_price_reasons'] == {'empty_article_response':1,'price_hidden':1}
            progress, = response.json()['passes']
            assert progress['sku_price_observations'] == {
                'with_saved_price_evidence':1,'without_saved_price_evidence':2,
            }
            for field in ('unique_products_read','pages','total','scope','last_observed_at','last_attempt_at','complete'):
                assert progress[field] == before[field]
            assert not progress.get('duplicate_or_invalid_ids')
        finally:
            await app.state.cursor_jobs.close()
            await jobs.close()

    finally:
        await engine.transport.close()


def test_price_retry_enriches_the_same_past_pass_and_ignores_a_replaced_pass(tmp_path):
    import json
    import sqlite3
    from contextlib import closing
    from datetime import datetime, timedelta, timezone

    progress = CatalogProgress(tmp_path)
    scope = {'source':'dixy','store':{'id':'1','address':ADDRESS},'channel':'dixy_http_store',
             'query':'творог'}
    today = datetime.now(timezone.utc)
    past = (today-timedelta(days=1)).timestamp()
    progress.record(**scope,ids=['100','101'],offset=0,total=2,complete=True,observed_at=past)

    prices = {'100':{'price_rub':79.99,'observed_at':today.isoformat()},
              '999':{'price_rub':10,'observed_at':today.isoformat()}}
    progress.record_price_evidence(**scope,pass_observed_at=past,sku_prices=prices,batch_id='retry')
    current, = progress.rows()
    assert not current['fresh'] and current['last_observed_at']==past
    assert current['sku_price_observations'] == {
        'with_saved_price_evidence':1,'without_saved_price_evidence':1,
    }
    older_prices = {'100':{'price_rub':99.99,'observed_at':(today-timedelta(minutes=1)).isoformat()}}
    progress.record_price_evidence(**scope,pass_observed_at=past,sku_prices=older_prices,batch_id='older-retry')
    with closing(sqlite3.connect(progress.path)) as db:
        manifest = json.loads(db.execute('SELECT data FROM passes').fetchone()[0])
    assert manifest['sku_prices'] == {'100':prices['100']}

    progress.record(**scope,ids=['100','101'],offset=0,total=2,complete=True,observed_at=today.timestamp())
    progress.record_price_evidence(**scope,pass_observed_at=past,sku_prices=prices,batch_id='late-retry')
    current, = progress.rows()
    assert current['fresh'] and 'sku_price_observations' not in current


@pytest.mark.asyncio
async def test_http_dixy_repairs_only_missing_amounts_of_successful_index_articles(tmp_path, monkeypatch):
    from sqlite3 import OperationalError

    from fastapi import FastAPI
    from grocery.catalog_queue import CatalogQueue
    from grocery.jobs import SearchJobs
    from grocery.shopping_api import install

    calls = connect(monkeypatch,'repair')
    engine = Engine(tmp_path)
    req = retail_search_request(query='творог',per_source_limit=10)
    store = Store(id='1',name='Дикси',address=ADDRESS,latitude=55.8084,longitude=37.7601)
    prior_day = time.time()-86400
    state = dict(source='dixy',store=store.model_dump(),sales_channel='dixy_http_store',
                 query=req.query,offset=0,next_offset=None,limit=10,total_index_hits=5,
                 scope='network_index_then_store_article_prices',read_at=prior_day,
                 product_ids=['100','101','102','103','110'],unresolved_product_ids=['102'],
                 unresolved_reasons={'102':'numeric_price_missing'})
    cursor = engine.catalog_queue.record(req,state)
    progress = CatalogProgress(tmp_path)
    progress.record_price_evidence('dixy',state['store'],'dixy_http_store',req.query,prior_day,
        {'103':{'price_rub':99.99,'observed_at':'2026-01-01T10:00:00+00:00'}},batch_id='archived-price')
    before, = progress.rows()
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    try:
        async with httpx.AsyncClient(base_url='http://test',transport=httpx.ASGITransport(app=app)) as client:
            async def repair():
                result = (await client.post('/api/catalog-queue/continue',json={
                    'queue_id':cursor['id'],'expected_last_attempt':cursor['last_attempt'],
                    'repair_price_evidence':True,'max_requests':17,'budget_seconds':25,
                })).raise_for_status().json()
                while result.get('status')=='running':
                    result = (await client.get('/api/catalog-queue/jobs/'+result['job_id'])).raise_for_status().json()
                return result

            def unavailable(*args, **kwargs):
                raise OperationalError('test interruption before applying the repair')

            with monkeypatch.context() as interrupted:
                interrupted.setattr(CatalogProgress,'record_price_evidence',unavailable)
                first = await repair()
            assert (first['checked'],first['confirmed'],first['remaining'],first['new_index_position']) == (2,1,2,10)
            restarted = CatalogQueue(tmp_path)
            batch, = restarted.batches(pending='depth')
            assert set(batch['depth']['sku_prices']) == {'100'} and batch['offers'] == []
            started = restarted.get(cursor['id'])
            assert started['unresolved_ids'] == ['102'] and started.get('price_retry') is None
            assert started['state']['next_offset'] is None
            assert started['last_attempt'] == cursor['last_attempt']
            second = await repair()
            assert (second['checked'],second['confirmed'],second['remaining'],second['new_index_position']) == (1,1,1,20)
            searched = [call.url.params['searchQuery'] for call in calls if call.url.path=='/ajax/json.php']
            assert searched == ['100','101','110']
            after, = (await client.get('/api/catalog-progress')).raise_for_status().json()['passes']
            assert after['sku_price_observations'] == {
                'with_saved_price_evidence':3,'without_saved_price_evidence':2,
            }
            for field in ('unique_products_read','pages','total','scope','last_observed_at','last_attempt_at','complete','fresh'):
                assert after[field] == before[field]
            assert restarted.batches(pending='depth') == []
            assert restarted.batches(pending='events') == []
            limited = await repair()
            assert limited['stop_reason'] == 'rate_limited'
            after_denial = len(calls)
            regular = (await client.post('/api/catalog-queue/continue',json={
                'queue_id':cursor['id'],'retry_prices':True,'budget_seconds':25,
            })).raise_for_status().json()
            while regular.get('status')=='running':
                regular = (await client.get('/api/catalog-queue/jobs/'+regular['job_id'])).raise_for_status().json()
            assert regular['status'] == 'backoff' and len(calls) == after_denial
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()


def test_article_and_package_must_both_match_and_index_shape_is_bounded():
    c={'id':'ЦТ00123','name':'Творог 200г'}
    assert matches_article({'title':'Творог 200г','url':'/product/tvorog-tst00123/'},c)
    assert matches_article({'title':'Творог 200г','url':'/product/tvorog-tst00123/','xml_id':'ЦТ00123'},c)
    assert not matches_article({'title':'Творог 200г','url':'https://example.com/product/tvorog-tst00123/'},c)
    assert not matches_article({'title':'Творог 200г','url':'/product/tvorog-tst00123/','xml_id':'00200'},c)
    assert not matches_article({'title':'Творог 400г','url':'/product/tvorog-tst00123/'},c)
    with pytest.raises(ValueError):index_page({'totalHits':2,'products':[c,c]},0,20)
    with pytest.raises(ValueError):index_page({'totalHits':30,'products':candidates()},0,4)
    with pytest.raises(ValueError):index_page({'totalHits':30,'products':[]},10,10)
    assert index_page({'totalHits':30,'products':[]},30,10)['products']==[]


def test_native_alphanumeric_article_does_not_discard_entire_index_page():
    item = {'id':'10J0077073','name':'Молоко М 3,2% 950мл ультрапастеризованное'}
    assert index_page({'totalHits':1,'products':[item]},0,10)['products'] == [item]
    assert matches_article({'title':item['name'],'url':'/product/moloko-10j0077073/'},item)
    assert not matches_article({'title':item['name'],'url':'/product/moloko-10j0077074/'},item)
    with pytest.raises(ValueError):
        index_page({'totalHits':1,'products':[dict(item,id='../10J0077073')]},0,10)


@pytest.mark.asyncio
async def test_empty_first_page_preserves_continuation_in_multichannel():
    state={'source':'dixy','next_offset':10}
    class Reader:
        async def search(self,req):return SourceResult(source='dixy',status='partial',browser_evidence={'pagination':[state]})
    r=await MultiCatalog('dixy',Reader(),None,Reader()).search(retail_search_request(query='творог'))
    assert r.browser_evidence['pagination']==[state]


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['ok', 'blocked', 'changed_total', 'foreground_waiter', 'budget_checkpoint', 'legacy_tail'])
async def test_dixy_multi_page_job_opens_one_worker_and_keeps_correct_cursor(tmp_path, monkeypatch, scenario):
    e=Engine(tmp_path)
    req=retail_search_request(query='творог')
    store=Store(id='1',name='Дикси',address=ADDRESS,latitude=55.8084,longitude=37.7601)
    state={'source':'dixy','store':store.model_dump(),'sales_channel':'dixy_web_store','query':req.query,
           'scope':'network_index_then_store_article_prices',
           'offset':0,'next_offset':0,'limit':10,'total_index_hits':3,'product_ids':[],'pages_read':0}
    prior = None
    if scenario=='legacy_tail':
        state = {**state,'offset':30,'next_offset':50,'total_index_hits':753,
                 'product_ids':[str(sku) for sku in range(100,120)],'pages_read':2,'read_at':time.time()}
        e.catalog_queue.record(req,state,advance=True)
        prior, = CatalogProgress(tmp_path).rows()
        assert prior['unique_products_read']==20 and not prior['starts_at_zero']
    starts=[]
    offsets=[]
    foreground_tasks=[]
    observed_foreground=[]

    async def foreground():
        async with e.search_lock.priority(0):
            observed_foreground.append(e.catalog_queue.current(req,state)['state']['next_offset'])

    async def with_worker(self, operation, *, ready_timeout):
        starts.append(self)
        try:
            return await operation()
        except NetworkBlocked:
            return SourceResult(source='dixy',status='network_blocked',error_code='access_check')

    async def page(self, _):
        assert self is starts[0]
        offset=self.continuation_state['next_offset']
        offsets.append(offset)
        if scenario=='foreground_waiter' and offset==0:
            foreground_tasks.append(asyncio.create_task(foreground()))
        if scenario=='blocked' and offset==2:
            raise NetworkBlocked('Third page blocked')
        next_state={**state,'offset':offset,'next_offset':offset+1 if offset<2 else None,
                    'total_index_hits':3,'product_ids':[str(offset+1)],
                    'unresolved_product_ids':[str(offset+1)],'pages_read':1}
        if scenario=='changed_total' and offset==1:
            next_state['total_index_hits']=4
        evidence = {'pagination':[next_state]}
        if scenario=='budget_checkpoint' and offset==1:
            next_state['stop_reason'] = 'request_budget'
            evidence['failure_scope'] = 'branch'
        return SourceResult(source='dixy',status='partial',stores=[store],
                            browser_evidence=evidence)

    monkeypatch.setattr(DixyNative,'with_worker',with_worker)
    monkeypatch.setattr(DixyNative,'read_catalog',page)
    try:
        sid=e._save_snapshot(req,[SourceResult(source='dixy',status='partial',
            browser_evidence={'pagination':[state]})])
        result=await more(e,sid,ContinueRequest(source='dixy',store_id='1',max_pages=3,
                                               yield_at_page_boundary=True))
        saved=e.catalog_queue.current(req,state)
        assert len(starts)==1
        if scenario=='changed_total':
            assert offsets==[0,1] and result['status']=='index_restarted'
            assert saved['state']['next_offset']==0 and saved['state']['total_index_hits']==4
            assert saved['status']=='pending' and saved['seen_ids']==[]
            assert saved['unresolved_ids']==['1']
        elif scenario=='foreground_waiter':
            await asyncio.gather(*foreground_tasks)
            assert offsets==[0] and observed_foreground==[1]
            assert result['continuation']['yielded_after_page']
            assert saved['status']=='pending' and saved['state']['next_offset']==1
        elif scenario=='budget_checkpoint':
            assert offsets==[0,1] and result['continuation']['stop_reason']=='request_budget'
            assert result['continuation']['failure_scope'] is None
            assert saved['status']=='pending' and saved['state']['next_offset']==2 and saved['retry_after']==0
        elif scenario=='legacy_tail':
            assert offsets==[0,1,2] and result['continuation']['pages_read']==3
            assert saved['status']=='complete' and saved['seen_ids']==['1','2','3']
            current, = CatalogProgress(tmp_path).rows()
            assert current['starts_at_zero'] and current['unique_products_read']==3
            previous = current['previous_pass']
            assert previous['index_candidates_read']==20 and previous['search_index_total']==753
            assert previous['observed_at']==prior['last_observed_at']
            assert previous['catalog_field_coverage']==prior['catalog_field_coverage']
        else:
            blocked=scenario=='blocked'
            assert offsets==[0,1,2]
            assert result['continuation']['pages_read']==(2 if blocked else 3)
            assert saved['state']['next_offset']==(2 if blocked else None)
            assert saved['status']==('paused' if blocked else 'complete')
    finally:
        await e.transport.close()


@pytest.mark.asyncio
async def test_http_capabilities_and_continuation_sources_agree(tmp_path):
    from fastapi import FastAPI
    from grocery.shopping_api import install
    from grocery.jobs import SearchJobs
    e=Engine(tmp_path);app=FastAPI();jobs=SearchJobs(e.search);install(app,e,jobs)
    sid=e._save_snapshot(retail_search_request(query='творог'),[])
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as c:
            caps=(await c.get('/api/shopping-capabilities')).json()
            pages=(await c.get('/api/search/'+sid+'/continuations')).json()
            assert 'dixy' in pages['supported_sources']==caps['pagination']
            assert 'perekrestok' in caps['review_texts']
            assert 'pyaterochka' in caps['review_texts_when_published']
    finally:await jobs.close();await e.transport.close()


@pytest.mark.asyncio
async def test_progress_uses_price_timestamp_from_each_dixy_cursor_channel(tmp_path):
    from fastapi import FastAPI
    from grocery.jobs import SearchJobs
    from grocery.models import Offer
    from grocery.shopping_api import install

    engine = Engine(tmp_path)
    app = FastAPI()
    jobs = SearchJobs(engine.search)
    install(app,engine,jobs)
    req = retail_search_request(query='творог')
    store = Store(id='1',name='Дикси',address=ADDRESS,latitude=55.8084,longitude=37.7601)
    quotes = [('dixy_http_store','direct','2026-12-03T10:00:00+00:00'),
              ('dixy_web_store','dixy_web_store','2026-12-03T10:01:00+00:00')]
    try:
        for cursor_channel, offer_channel, stamp in quotes:
            offer = Offer(id='100',name='Творог 200 г',source='dixy',price_rub=90,store=store,
                          store_context_verified=True,fulfillment='pickup',sales_channel=offer_channel,observed_at=stamp)
            engine.coverage_journal.record(req,SourceResult(source='dixy',status='partial',offers=[offer],observed_at=stamp))
            engine.catalog_queue.record(req,{'source':'dixy','store':store.model_dump(),'query':req.query,
                'sales_channel':cursor_channel,'offset':0,'next_offset':1,'limit':10,'total_index_hits':2,'product_ids':['100']})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            data=(await client.get('/api/catalog-progress')).json()
        assert {row['channel']:row['last_price_at'] for row in data['pending_reads']} == {
            channel:stamp for channel,_,stamp in quotes}
    finally:
        await app.state.cursor_jobs.close()
        await jobs.close()
        await engine.transport.close()
