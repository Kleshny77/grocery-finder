from contextlib import closing
import json
import sqlite3
import time

import httpx
import pytest

from grocery import amwine, amwine_photo_audit
from grocery.budget import Budget, current_budget
from grocery.catalog_progress import CatalogProgress
from grocery.engine import Engine
from grocery.models import now
from grocery.progress import current_job_id
from tests.test_amwine_category import AmwineCategoryAPI, PRICE_SCOPE, category_request, saved_passes
from tests.test_amwine_nutrition import entry, heading, page
from tests.test_amwine_photos import FIRST_PHOTO, SECOND_PHOTO
from tests.test_magnolia_category import category_api
from tests.test_perekrestok_category_head import queue_request


async def store_unchecked_cards(engine, monkeypatch):
    source = AmwineCategoryAPI()
    source.card_prices['002'] = 0
    source.card_availability['002'] = 'https://schema.org/OutOfStock'
    monkeypatch.setattr(amwine, 'BudgetClient', source.client)
    parse = amwine.product_from_html

    def product_images(html):
        card = parse(html)
        images = {'001': FIRST_PHOTO,'002': SECOND_PHOTO}
        return card | {'image':images.get(card['sku'])}

    monkeypatch.setattr(amwine,'product_from_html',product_images)
    token = current_budget.set(Budget(8))
    try:
        await engine.search(category_request())
    finally:
        current_budget.reset(token)
    row, = [item for item in engine.catalog_queue.rows() if item['source']=='amwine']
    assert source.cards == ['001','002','003'] and row['status']=='complete'
    return row


def image_response(url):
    current_budget.get().consume()
    return {'state':'working','url':url,'checked_at':now(),'mime':'image/png',
            'sha256':('a' if url.endswith(FIRST_PHOTO) else 'b')*64}


@pytest.mark.asyncio
async def test_amwine_photo_job_enriches_only_saved_cards_and_can_be_replayed(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    requested = []
    try:
        row = await store_unchecked_cards(engine,monkeypatch)
        before = saved_passes(tmp_path)[PRICE_SCOPE]

        async def verify(http, source, url):
            requested.append(url)
            assert source == 'amwine'
            return image_response(url)
        monkeypatch.setattr(amwine_photo_audit,'verify_photo',verify)

        async with category_api(engine) as client:
            audited = await queue_request(client,'amwine-photo-audit', {
                'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],
                'amwine_photo_limit':2,'max_requests':2,
            })
        assert audited['status'] == 'photos_audited'
        assert audited['field_audit']['photos_written'] == 2
        assert audited['field_coverage']['working_photo'] == {'confirmed':2,'total':3}
        assert requested == [amwine.BASE+FIRST_PHOTO,amwine.BASE+SECOND_PHOTO]
        after = saved_passes(tmp_path)[PRICE_SCOPE]
        assert {k:v for k,v in after.items() if k!='sku_card_observations'} == {
            k:v for k,v in before.items() if k!='sku_card_observations'}
        for article, card in before['sku_card_observations'].items():
            saved = after['sku_card_observations'][article]
            assert {k:v for k,v in saved.items() if k not in ('photo','photo_attempt')} == card
        assert '002' not in after['sku_prices']
        assert 'photo' in after['sku_card_observations']['002']

        replay_id = current_job_id.set(audited['job_id'])
        try:
            replay = await amwine_photo_audit.audit_photos(engine,row['id'],2,25,
                                                          expected_last_attempt=row['last_attempt'])
        finally:
            current_job_id.reset(replay_id)
        assert replay['field_audit'] == audited['field_audit']
        assert requested == [amwine.BASE+FIRST_PHOTO,amwine.BASE+SECOND_PHOTO]
        assert saved_passes(tmp_path)[PRICE_SCOPE] == after
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', ['card','cursor'])
async def test_amwine_photo_job_rejects_an_observation_if_identity_changes(tmp_path, monkeypatch, changed):
    engine = Engine(tmp_path)
    try:
        row = await store_unchecked_cards(engine,monkeypatch)
        before = saved_passes(tmp_path)[PRICE_SCOPE]

        async def verify(http, source, url):
            if changed == 'card':
                record = saved_passes(tmp_path)[PRICE_SCOPE]
                record['sku_card_observations']['001']['name'] = 'Шоколад 001 80 г'
                with closing(sqlite3.connect(CatalogProgress(tmp_path).path)) as db,db:
                    db.execute('UPDATE passes SET data=? WHERE key=?',(json.dumps(record),record['key']))
            else:
                updated = row | {'last_attempt':row['last_attempt']+1}
                with closing(sqlite3.connect(engine.catalog_queue.path)) as db,db:
                    db.execute('UPDATE cursors SET data=? WHERE id=?',(json.dumps(updated),updated['id']))
            return image_response(url)
        monkeypatch.setattr(amwine_photo_audit,'verify_photo',verify)

        async with category_api(engine) as client:
            audited = await queue_request(client,'amwine-photo-identity-race', {
                'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],
                'amwine_photo_limit':1,'max_requests':1,
            })
        assert audited['status'] == 'catalog_generation_changed'
        after = saved_passes(tmp_path)[PRICE_SCOPE]
        assert 'photo' not in after['sku_card_observations']['001']
        assert after['sku_prices'] == before['sku_prices']
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_amwine_photo_job_honors_retry_after_and_preserves_a_completed_image(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    calls = []
    try:
        row = await store_unchecked_cards(engine,monkeypatch)

        async def verify(http, source, url):
            calls.append(url)
            if len(calls) == 1:
                return image_response(url)
            current_budget.get().consume()
            request = httpx.Request('GET',url)
            response = httpx.Response(429,headers={'Retry-After':'1200'},request=request)
            response.raise_for_status()
        monkeypatch.setattr(amwine_photo_audit,'verify_photo',verify)
        stamp = time.time()
        async with category_api(engine) as client:
            body = {'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],
                    'amwine_photo_limit':2,'max_requests':2}
            result = await queue_request(client,'amwine-photo-rate-limited',body)
            assert result['status'] == 'rate_limited'
            assert result['retry_after'] >= stamp+1200
            assert result['field_audit']['photos_written'] == 1
            again = await queue_request(client,'amwine-photo-paused',body)
            assert again['status'] == 'backoff'
        assert len(calls) == 2
        assert 'photo' in saved_passes(tmp_path)[PRICE_SCOPE]['sku_card_observations']['001']
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('shape,expected_status', [
    ('exact','photo_candidates_read'), ('repacked','photo_candidates_read'),
    ('wrong_branch','store_context_unverified'), ('too_small','request_budget'),
])
async def test_amwine_recovery_rereads_only_missing_exact_cards(
        tmp_path, monkeypatch, shape, expected_status):
    engine = Engine(tmp_path)
    try:
        row = await store_unchecked_cards(engine,monkeypatch)
        before = saved_passes(tmp_path)[PRICE_SCOPE]
        source = AmwineCategoryAPI()
        source.card_prices['003'] = 369
        source.card_availability['003'] = 'https://schema.org/OutOfStock'
        if shape == 'wrong_branch':
            source.card_failure = 'store'
        monkeypatch.setattr(amwine_photo_audit,'BudgetClient',source.client)
        parse = amwine_photo_audit.product_from_html
        recovery_image = '/upload/resize_cache/iblock/abc/920_920_1/third.jpeg'

        def exact_card(html):
            product = parse(html)
            if shape == 'repacked':
                product['name'] = 'Шоколад 003 80 г'
            return product | {'image':recovery_image}

        monkeypatch.setattr(amwine_photo_audit,'product_from_html',exact_card)

        async def verify(http, source_id, url):
            assert source_id == 'amwine' and url == amwine.BASE+recovery_image
            return image_response(url)
        monkeypatch.setattr(amwine_photo_audit,'verify_photo',verify)

        async with category_api(engine) as client:
            audited = await queue_request(client,'amwine-candidate-recovery', {
                'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],
                'amwine_photo_limit':4,'amwine_photo_recover':True,
                'max_requests':2 if shape == 'too_small' else 6,
            })
            assert audited['status'] == expected_status
            after = saved_passes(tmp_path)[PRICE_SCOPE]
            assert source.cards == ([] if shape == 'too_small' else ['003'])
            if shape in {'wrong_branch','too_small'}:
                assert before == after
                return

            assert audited['request_budget']['used'] == 3
            assert audited['field_audit']['photos_written'] == 0
            card = after['sku_card_observations']['003']
            assert after['sku_prices'] == before['sku_prices']
            assert {k:v for k,v in card.items() if k not in ('photo_candidate','photo_candidate_attempt')} == (
                before['sku_card_observations']['003'])
            assert card['photo_candidate_attempt']['state'] == ('found' if shape == 'exact' else 'variant_changed')
            assert (card.get('photo_candidate') == amwine.BASE+recovery_image) == (shape == 'exact')
            assert not amwine_photo_audit.field_plan(CatalogProgress(tmp_path),row,now=time.time(),recover=True)['ready']
            assert audited['field_coverage']['working_photo'] == {'confirmed':0,'total':3}

            if shape == 'exact':
                # Only the recovered URL is ready after we defer the two older fixture candidates.
                for sku in ('001','002'):
                    after['sku_card_observations'][sku]['photo_attempt'] = {'retry_after':time.time()+3600}
                with closing(sqlite3.connect(CatalogProgress(tmp_path).path)) as db,db:
                    db.execute('UPDATE passes SET data=? WHERE key=?',(json.dumps(after),after['key']))
                verified = await queue_request(client,'amwine-recovered-candidate-proof', {
                    'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],
                    'amwine_photo_limit':4,'max_requests':4,
                })
                assert verified['field_coverage']['working_photo'] == {'confirmed':1,'total':3}
                assert saved_passes(tmp_path)[PRICE_SCOPE]['sku_prices'] == before['sku_prices']
    finally:
        await engine.transport.close()


FULL_LABEL = page(entry(
    heading('Пищевая ценность на 100 г', 'Белки — 45 г, жиры — 0,3 г, углеводы — 2 г')
    + heading('Энергетическая ценность на 100 г', '745 кДж / 190 ккал')))
PARTIAL_LABEL = page(entry('<p>Белки — 48 г, жиры — 7 г</p>'
                          + heading('Энергетическая ценность на 100 г','255 ккал'),
                          'Пищевая ценность на 100 г'))


@pytest.mark.asyncio
async def test_amwine_saves_visible_labels_in_normal_offer_and_catalog_progress(tmp_path, monkeypatch):
    source = AmwineCategoryAPI()
    source.card_prices['002'] = 0
    source.card_availability['002'] = 'https://schema.org/OutOfStock'
    source.card_detail_markup = {'001':PARTIAL_LABEL,'002':FULL_LABEL}
    monkeypatch.setattr(amwine,'BudgetClient',source.client)
    engine = Engine(tmp_path)
    try:
        token = current_budget.set(Budget(8))
        try:
            result = await engine.search(category_request())
        finally:
            current_budget.reset(token)
        offers = {offer.metrics['catalog_read']['retailer_article']:offer
                  for source_result in engine._get_snapshot(result['search_id']).results
                  for offer in source_result.offers}
        assert offers['001'].nutrition.kcal == 255 and offers['001'].nutrition.carbs is None
        assert '002' not in offers
        saved = saved_passes(tmp_path)[PRICE_SCOPE]['sku_card_observations']
        assert saved['002']['nutrition'] == {'basis':'100g','kcal':190,'protein':45,'fat':.3,'carbs':2,
                                           'evidence':saved['002']['url']}
        assert saved['002']['nutrition_observed_at'] == saved['002']['observed_at']
        assert saved['002']['published_availability'] == 'out_of_stock'
        async with category_api(engine) as client:
            rows = (await client.get('/api/catalog-progress')).raise_for_status().json()['passes']
        branch, = (row for row in rows if row['source']=='amwine' and row['scope']==PRICE_SCOPE)
        assert branch['catalog_field_coverage']['nutrition'] == {
            'confirmed':1,'total':3,'bases':{'100g':1,'100ml':0}}
        assert branch['catalog_field_coverage']['price']['confirmed'] == 2
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_amwine_nutrition_audit_uses_exact_legacy_cards_and_keeps_other_evidence(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    try:
        row = await store_unchecked_cards(engine,monkeypatch)
        record = saved_passes(tmp_path)[PRICE_SCOPE]
        for card in record['sku_card_observations'].values():
            card['nutrition_status'] = 'not_read'
            card.pop('nutrition_observed_at')
        with closing(sqlite3.connect(CatalogProgress(tmp_path).path)) as db,db:
            db.execute('UPDATE passes SET data=? WHERE key=?',(json.dumps(record),record['key']))
        source = AmwineCategoryAPI()
        source.card_prices['002'] = 369
        source.card_detail_markup = {'001':PARTIAL_LABEL,'002':FULL_LABEL,'003':FULL_LABEL}
        source.card_failure = 'sku'
        monkeypatch.setattr(amwine_photo_audit,'BudgetClient',source.client)
        async with category_api(engine) as client:
            audited = await queue_request(client,'amwine-nutrition-audit', {
                'queue_id':row['id'],'expected_last_attempt':row['last_attempt'],
                'amwine_nutrition_limit':4,'max_requests':6,
            })
        assert audited['status'] == 'nutrition_audited'
        assert source.cards == ['001','002','003'] and audited['request_budget']['used'] == 5
        assert audited['field_audit']['outcomes'] == {'001':'partial','002':'complete','003':'variant_changed'}
        assert audited['field_coverage']['nutrition']['confirmed'] == 1
        after = saved_passes(tmp_path)[PRICE_SCOPE]
        assert {k:v for k,v in after.items() if k!='sku_card_observations'} == {
            k:v for k,v in record.items() if k!='sku_card_observations'}
        changed = {'nutrition','nutrition_basis','nutrition_status','nutrition_observed_at','nutrition_attempt'}
        for sku, card in record['sku_card_observations'].items():
            saved = after['sku_card_observations'][sku]
            assert {k:v for k,v in saved.items() if k not in changed} == {
                k:v for k,v in card.items() if k not in changed}
        assert after['sku_card_observations']['002']['published_availability'] == 'out_of_stock'
        assert after['sku_card_observations']['001']['nutrition'].get('carbs') is None
        assert 'nutrition' not in after['sku_card_observations']['003']
        assert not amwine_photo_audit.field_plan(CatalogProgress(tmp_path),row,now=time.time(),nutrition=True)['ready']
    finally:
        await engine.transport.close()
