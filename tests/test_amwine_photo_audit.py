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
