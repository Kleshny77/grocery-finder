import pytest
from grocery.product_links import magnit_product_url, live_magnit_url
from grocery.providers import Magnit
from grocery.models import SearchRequest
from grocery.selected_refresh import read_magnit
from test_providers import MagnitTransport


def test_native_seo_path_keeps_exact_branch_and_catalog():
    url = magnit_product_url('1000443923', '774882', '1', {
        'seoCode': 'concept_fusion_1000ml',
        'pageUrl': 'https://magnit.ru/product/1000443923?source=shareProduct'})
    assert url == 'https://magnit.ru/product/1000443923-concept_fusion_1000ml?shopCode=774882&shopType=1&catalogType=1'


@pytest.mark.parametrize('page', [
    'https://magnit.ru/product/1',
    'https://magnit.ru/product/2-other',
    'https://example.org/product/1-other',
    'https://magnit.ru@evil.example/product/1-other'])
def test_missing_or_wrong_native_path_has_no_invented_product_link(page):
    assert magnit_product_url('1','2','1',{'pageUrl':page}) is None


def test_exact_native_full_path_is_a_valid_fallback():
    assert magnit_product_url('1','2','1',{'pageUrl':'https://magnit.ru/product/1-native_slug'}) == 'https://magnit.ru/product/1-native_slug?shopCode=2&shopType=1&catalogType=1'


def test_live_link_keeps_zone_and_never_substitutes_unrecognized_location():
    from grocery.zones import location_for
    req=SearchRequest(query='11',location=location_for('pokra',2000))
    assert live_magnit_url('11','2',req)=='http://127.0.0.1:8847/products/magnit/11?radius_m=2000&zone=pokra&store=2'
    req.location.latitude+=.02
    assert live_magnit_url('11','2',req) is None


@pytest.mark.asyncio
async def test_search_and_selected_refresh_both_replace_short_share_links():
    transport=MagnitTransport()
    transport.detail_overrides={'pageUrl':'https://magnit.ru/product/1?shopCode=1&shopType=1&catalogType=1&source=shareProduct'}
    old=(await Magnit(transport).search(SearchRequest(query='творог'))).offers[0]
    assert '/product/1-tvorog_200g?' in old.url
    old.url='https://magnit.ru/product/1'
    new=await read_magnit(transport,old)
    assert new.url=='https://magnit.ru/product/1-tvorog_200g?shopCode=1&shopType=1&catalogType=1'
    assert new.price_rub==old.price_rub


def test_watch_report_uses_photo_card_for_old_offer_without_live_link():
    from grocery.deal_report import photo_link
    from urllib.parse import urlsplit, parse_qs
    offer = {'source': 'magnit', 'id': '8000095220', 'store': {'id': '773579'},
             'url': 'https://magnit.ru/product/8000095220-brownie?shopType=16'}
    result = urlsplit(photo_link(offer))
    assert result.path == '/products/magnit/8000095220'
    assert parse_qs(result.query)['store_type'] == ['16']
    assert parse_qs(result.query)['store'] == ['773579']
