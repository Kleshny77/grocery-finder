from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
import time

import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import CatalogQueue
from grocery.dixy_progress import ANCHOR_SCOPE, address_field_anchors
from grocery.models import Offer


STORE = {'id': '1354', 'name': 'Дикси', 'address': 'Москва, Тестовая улица, д. 2',
         'latitude': 55.75, 'longitude': 37.6}
CHANNEL = 'dixy_web_store'
ARTICLE = '10J0077073'
BATCH = 'legacy-page'


def save_batch(queue, depth, raw):
    with closing(sqlite3.connect(queue.path)) as db, db:
        db.execute("""INSERT INTO catalog_batches VALUES
            (?, 'old-job', ?, ?, ?, 1, 1)""",
            (BATCH, depth['observed_at'], json.dumps(depth), json.dumps([raw])))


@pytest.mark.parametrize('mismatch', [
    None, 'no_receipt', 'generation', 'store', 'coords', 'cache', 'lookup', 'article', 'personal',
    'reference_price', 'fresh_price', 'outdated_page', 'partial_page', 'no_pages',
])
def test_legacy_address_price_projection_is_additive(tmp_path, mismatch):
    queue, progress = CatalogQueue(tmp_path), CatalogProgress(tmp_path)
    stamp = time.time() - (90000 if mismatch == 'outdated_page' else 60)
    observed = datetime.fromtimestamp(stamp - 2, timezone.utc).isoformat()
    url = f'https://dixy.ru/product/moloko-950ml-{ARTICLE.lower()}/'
    title = 'Молоко 950 мл'
    depth = dict(source='dixy', store=STORE, channel=CHANNEL, query='молоко', ids=[ARTICLE],
                 scope=ANCHOR_SCOPE, total=30, next_offset=1, pages_read=1, observed_at=stamp)
    if mismatch in ('partial_page', 'no_pages'):
        depth['error'] = 'catalog_read_failed'
        depth['pages_read'] = int(mismatch == 'partial_page')
    offer = Offer(source='dixy', id='9001', name=title, amount=950, amount_unit='ml',
                  price_rub=69.95, requires_loyalty=True, store=STORE, url=url, sales_channel=CHANNEL,
                  store_context_verified=True, price_context_method='native_store_directory_and_product_address',
                  fulfillment='pickup', observed_at=observed, evidence_urls=[
                      f'https://dixy.ru/ajax/json.php?block=quickSearch&searchQuery={ARTICLE}',
                      'https://dixy.ru/ajax/ajax.php', 'https://dixy.ru/ajax/stores-json.php'])
    raw = offer.model_dump(mode='json', exclude={'price_audience'})
    if mismatch == 'store':
        raw['store']['id'] = 'another'
    if mismatch == 'coords':
        raw['store']['longitude'] += .01
    if mismatch == 'cache':
        raw['cache_hit'] = True
    if mismatch == 'lookup':
        raw['evidence_urls'][0] = 'https://dixy.ru/ajax/json.php?block=quickSearch&searchQuery=milk'
    if mismatch == 'article':
        raw['url'] = url.replace(ARTICLE.lower(), '10j0077074')
    if mismatch == 'personal':
        raw['price_audience'] = 'personal'
    if mismatch == 'reference_price':
        raw['price_is_reference_only'] = True
    existing_prices = {ARTICLE:{'price_rub':100}} if mismatch == 'fresh_price' else None
    progress.record(**depth, batch_id='other' if mismatch == 'no_receipt' else BATCH,
                    sku_prices=existing_prices)
    if mismatch == 'generation':
        progress.record(**(depth | {'observed_at':stamp+5}),batch_id='new-generation')
    save_batch(queue,depth,raw)
    before = progress.saved_pass('dixy',STORE['id'],CHANNEL,'молоко')

    queue.project_depth()
    after = progress.saved_pass('dixy',STORE['id'],CHANNEL,'молоко')
    if mismatch not in (None, 'outdated_page', 'partial_page'):
        assert after == before
    else:
        restored = after['sku_prices'][ARTICLE]
        assert restored['observed_at'] == observed
        assert restored['requires_loyalty'] is True
        assert 'price_audience' not in restored
        assert address_field_anchors(after)[ARTICLE]['price_rub'] == 69.95
        branch, = progress.dixy_branch_coverage(STORE['id'])
        assert branch['dated_price_last_24h'] == {'confirmed':int(mismatch != 'outdated_page'), 'total':1}
        assert {k:v for k,v in after.items() if k not in ('sku_prices','sku_card_observations')} == before
    CatalogQueue(tmp_path).project_depth()
    assert progress.saved_pass('dixy',STORE['id'],CHANNEL,'молоко') == after
