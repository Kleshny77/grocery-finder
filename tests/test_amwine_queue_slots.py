import sqlite3
import time

import pytest

from grocery.catalog_progress import CatalogProgress
from grocery.catalog_queue import am_listing_progress, amwine_card_progress, amwine_manifest_articles


LISTING_SCOPE = 'published_product_category'
CARD_SCOPE = 'category_then_branch_cards'
STORE = {'id':'9901','address':'Москва, Тестовая улица, 4','name':'Ароматный мир'}


def row(native_id, article, path=None):
    return {'id':native_id,'article':article,'path':path or f'/catalog/sok-{native_id}/'}


def slot_counts(read, unknown, total):
    return {'rows_read':read,'rows_without_article':unknown,'reported_rows':total}


def listing_state(rows, total, *, offset=0, complete=False):
    return {'am_category':'/catalog/product/','am_listing_rows':rows,'am_listing_total':total,
            'am_listing_next_page':None if complete else 2,'total_index_hits':total if complete else None,
            'am_listing_batch':{
                'offset':offset,'next_offset':None if complete else len(rows),'total':total,
                'complete':complete,'ids':[r['article'] for r in rows[offset:] if r['article'] is not None],
                'pages_read':1,'observed_at':time.time(),
                'amwine_listing_slots':slot_counts(len(rows),sum(r['article'] is None for r in rows),total),
            }}


def test_listing_page_with_no_articles_still_advances_slot_cursor():
    first = listing_state([row('1',None),row('2',None)], 3)
    projected = am_listing_progress(first)
    assert projected['ids'] == []
    assert projected['next_offset'] == 2
    assert projected['amwine_listing_slots'] == slot_counts(2,2,3)
    tail = listing_state(first['am_listing_rows']+[row('3','003')],3,offset=2,complete=True)
    projected = am_listing_progress(tail,first)
    assert projected['ids'] == ['003']
    assert projected['amwine_listing_slots'] == slot_counts(3,2,3)


def test_missing_article_must_not_share_another_native_rows_path():
    known = row('1','001')
    duplicate_path = known['path']
    assert amwine_manifest_articles([known,row('2','002',duplicate_path)]) == ['001','002']
    with pytest.raises(ValueError,match='am_listing_context_unverified'):
        amwine_manifest_articles([known,row('2',None,duplicate_path)])
    with pytest.raises(ValueError,match='am_listing_context_unverified'):
        amwine_manifest_articles([known,row('1',None)])


def test_resolving_articles_requires_exact_attempted_slot_and_branch_record():
    listed = [row('1',None),row('2','002'),row('3',None)]
    state = listing_state(listed,3,complete=True) | {
        'am_candidates':[row('1','001'),row('2','002'),row('3',None)],
        'am_card_slots':slot_counts(3,1,3),'am_article_resolution_failures':{'3':'article_missing'},
    }
    assert amwine_card_progress(state,None,0,None,3,['001','002'],{'001':{}},
                                listing_validated=False) == slot_counts(3,1,3)
    with pytest.raises(ValueError,match='am_card_article_unverified'):
        amwine_card_progress(state,None,0,None,3,['001','002'],{},listing_validated=False)
    with pytest.raises(ValueError,match='am_card_article_unverified'):
        amwine_card_progress(state,None,0,None,3,['002','001'],{'001':{}},listing_validated=False)
    swapped = state | {'am_candidates':[row('1','001','/catalog/renamed/'),row('2','002'),row('3',None)]}
    with pytest.raises(ValueError,match='am_card_article_unverified'):
        amwine_card_progress(swapped,None,0,None,3,['001','002'],{'001':{}},listing_validated=False)


def test_slot_only_tail_does_not_signal_complete_assortment(tmp_path):
    progress = CatalogProgress(tmp_path)
    common = dict(source='amwine',store=STORE,channel='direct',query='категория продукты',scope=LISTING_SCOPE,
                  pass_context=LISTING_SCOPE,total=3)
    progress.record(**common,ids=[],next_offset=2,
                    amwine_listing_slots=slot_counts(2,2,3))
    progress.record(**common,ids=['003'],offset=2,complete=True,
                    amwine_listing_slots=slot_counts(3,2,3))
    report, = progress.rows()
    assert report['amwine_listing_slots'] == slot_counts(3,2,3)
    assert report['end_reached'] is True
    assert report['complete'] is False
    assert report['unique_products_read'] == 1
    assert report['percent'] == 33.3
    with sqlite3.connect(progress.path) as db:
        assert db.execute('SELECT count(*) FROM coverage_signal_series').fetchone()[0] == 0


def test_all_resolved_cards_keep_complete_card_pass_after_legacy_prefix(tmp_path):
    progress = CatalogProgress(tmp_path)
    common = dict(source='amwine',store=STORE,channel='direct',query='категория продукты',scope=CARD_SCOPE,
                  pass_context=CARD_SCOPE,total=2)
    progress.record(**common,ids=['001'],next_offset=1)
    progress.record(**common,ids=['002'],offset=1,complete=True,
                    amwine_card_slots=slot_counts(2,0,2))
    report, = progress.rows()
    assert report['amwine_card_slots'] == slot_counts(2,0,2)
    assert report['complete'] is True
    assert report['full_assortment_verified'] is False
    assert report['percent'] == 100


def test_slot_count_with_missing_articles_is_not_a_sku_denominator(tmp_path):
    progress = CatalogProgress(tmp_path)
    common = dict(source='amwine',store=STORE,channel='direct',query='категория продукты',scope=CARD_SCOPE,
                  pass_context=CARD_SCOPE,total=3)
    progress.record(**common,ids=['001'],next_offset=2,
                    amwine_card_slots=slot_counts(2,1,3))
    report, = progress.rows()
    assert report['catalog_field_coverage']['assortment'] == {
        'confirmed':1,'total':None,'total_basis':'unknown',
    }
    progress.record(**common,ids=['002','003'],offset=2,complete=True)
    report, = progress.rows()
    assert report['end_reached'] is True
    assert report['complete'] is False
    assert report['percent'] is None
    with sqlite3.connect(progress.path) as db:
        assert db.execute('SELECT count(*) FROM coverage_signal_series').fetchone()[0] == 0


def test_unattempted_missing_article_hides_sku_denominator_until_resolved(tmp_path):
    progress = CatalogProgress(tmp_path)
    common = dict(source='amwine',store=STORE,channel='direct',query='категория продукты',scope=CARD_SCOPE,
                  pass_context=CARD_SCOPE,total=2)
    progress.record(**common,ids=['001'],next_offset=1,
                    amwine_card_slots=slot_counts(1,0,2),amwine_unidentified_manifest_rows=1)
    report, = progress.rows()
    assert report['amwine_card_slots'] == slot_counts(1,0,2)
    assert report['amwine_unidentified_manifest_rows'] == 1
    assert report['catalog_field_coverage']['assortment'] == {
        'confirmed':1,'total':None,'total_basis':'unknown',
    }

    progress.record(**common,ids=['002'],offset=1,complete=True,
                    amwine_card_slots=slot_counts(2,0,2),amwine_unidentified_manifest_rows=0)
    report, = progress.rows()
    assert report.get('amwine_unidentified_manifest_rows',0) == 0
    assert report['catalog_field_coverage']['assortment'] == {
        'confirmed':2,'total':2,'total_basis':'source_reported',
    }
    assert report['complete'] is True
    assert report['full_assortment_verified'] is False
