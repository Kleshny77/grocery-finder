import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from grocery.edadeal import EdadealStoreReader, RETAILER, SHOPS, parse_offer
from grocery.models import SearchRequest, Store, now
from grocery.promotion_scan import PromotionScanRequest

SHOP, ADDRESS = SHOPS['37PB']


def row(i, **extra):
    return {'uuid': f'00000000-0000-0000-0000-{i:012d}', 'itemType': 'offer', 'onlineRetailer': False,
            'partner': {'uuid': RETAILER}, 'title': f'Товар {i} 100г', 'quantity': 100, 'quantityUnit': 'г',
            'priceData': {'new': {'type': 'value', 'value': 5000}, 'meta': {'currencyCode': 'RUB'}}, **extra}


class Reader(EdadealStoreReader):
    def __init__(self, pages, total, mismatch=False):
        self.pages, self.total, self.mismatch = pages, total, mismatch

    async def get(self, path, params, req):
        if path.startswith('shops/'):
            return {'shopUuid': SHOP, 'retailerUuid': RETAILER, 'address': ADDRESS,
                    'lat': 55.80830824, 'lon': 37.76008857}
        offset = params['offset']
        return {'total': self.total, 'items': self.pages[offset],
                'facet': {'request': json.dumps({'text': '', 'filters': {
                    's_shop_uuid': ['other' if offset and self.mismatch else SHOP],
                    's_retailer_uuid': [RETAILER]}})}}


async def read(reader, **kwargs):
    return await reader.read_store_catalog(SearchRequest(query='не совпадает с товарами', per_source_limit=10),
        '37PB', SHOP, ADDRESS, retailer=RETAILER, source='pyaterochka', store_name='Пятёрочка', scan=True, **kwargs)


@pytest.mark.asyncio
async def test_scan_reads_beyond_two_pages_and_does_not_apply_keyword_filter():
    r = Reader({0: [row(i) for i in range(10)], 10: [row(i) for i in range(10,20)],
                20: [row(i) for i in range(20,25)]}, 25)
    result = await read(r, max_pages=3)
    assert len(result.offers) == 25
    evidence = result.browser_evidence['catalog_scan']
    assert evidence['complete'] and evidence['unique_rows'] == 25 and evidence['pages_read'] == 3
    assert evidence['kind'] == 'published_promotions' and result.status == 'partial'


@pytest.mark.asyncio
async def test_changed_shop_filter_on_later_page_is_rejected():
    r = Reader({0: [row(i) for i in range(10)], 10: [row(20)]}, 11, mismatch=True)
    with pytest.raises(ValueError, match='Unscoped'):
        await read(r, max_pages=2)


@pytest.mark.asyncio
async def test_repeated_short_pages_and_tail_only_never_claim_complete_feed():
    r = Reader({0: [row(i) for i in range(10)], 10: [row(i) for i in range(10)]}, 20)
    result = await read(r)
    assert not result.browser_evidence['catalog_scan']['complete']
    assert result.browser_evidence['catalog_scan']['stop_reason'] == 'repeated_page'
    result = await read(Reader({0: []}, 10))
    assert not result.browser_evidence['catalog_scan']['complete']
    result = await read(Reader({10: [row(11)]}, 11), start_offset=10)
    assert not result.browser_evidence['catalog_scan']['complete']
    result = await read(Reader({0: [row(i) for i in range(10)], 10: [row(9), row(11)]}, 12))
    evidence = result.browser_evidence['catalog_scan']
    assert not evidence['complete'] and evidence['duplicate_rows'] == 1
    assert evidence['stop_reason'] == 'overlapping_pages'
    result = await read(Reader({0: [row(1), row(1)]}, 2))
    assert not result.browser_evidence['catalog_scan']['complete']
    assert result.browser_evidence['catalog_scan']['stop_reason'] == 'missing_rows'


@pytest.mark.asyncio
async def test_future_promotions_remain_separate_from_current_prices():
    future = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp() * 1000)
    result = await read(Reader({0: [row(1, dateStart=future), row(2)]}, 2))
    assert len(result.offers) == 1
    evidence = result.browser_evidence['catalog_scan']
    assert evidence['future_rows'] == 1 and evidence['payable_offers'] == 1 and evidence['complete']


@pytest.mark.asyncio
async def test_partial_overlap_preserves_later_unique_offers_without_claiming_completeness():
    reader = Reader({0: [row(i) for i in range(10)],
                     10: [row(i) for i in range(9, 19)],
                     20: [row(i) for i in range(20, 25)]}, 25)
    result = await read(reader, max_pages=3)
    scan = result.browser_evidence['catalog_scan']
    assert len(result.offers) == scan['unique_rows'] == 24
    assert scan['pages_read'] == 3 and scan['duplicate_rows'] == 1
    assert not scan['complete'] and scan['next_offset'] == 0
    assert scan['stop_reason'] == 'overlapping_pages'


@pytest.mark.asyncio
async def test_transient_later_page_failure_preserves_prices_and_resumable_offset():
    class UnavailableSecondPage(Reader):
        async def get(self, path, params, req):
            if params.get('offset') == 10:
                raise httpx.ReadTimeout('Temporary failure')
            return await super().get(path, params, req)

    reader = UnavailableSecondPage({0: [row(i) for i in range(10)]}, 25)
    result = await read(reader, max_pages=3)
    scan = result.browser_evidence['catalog_scan']
    assert len(result.offers) == scan['unique_rows'] == 10
    assert not scan['complete'] and result.truncated and scan['next_offset'] == 10
    assert scan['stop_reason'] == 'page_read_failed'


@pytest.mark.asyncio
async def test_publisher_window_does_not_count_as_full_feed():
    result = await read(Reader({i: [row(j) for j in range(i, i + 10)] for i in range(0, 600, 10)}, 600),
                        max_pages=60)
    scan = result.browser_evidence['catalog_scan']
    assert scan['unique_rows'] == 600 and scan['window_limited']
    assert not scan['complete'] and scan['next_offset'] is None


@pytest.mark.asyncio
async def test_promotion_category_must_match_filter_and_item(tmp_path):
    category = '00000000-0000-0000-0000-000000000033'

    class CategoryReader(Reader):
        async def get(self, path, params, req):
            page = await super().get(path, params, req)
            if path == 'search':
                assert params['segmentUuid'] == category
                facet = json.loads(page['facet']['request'])
                facet['filters']['s_segment_uuid'] = [category]
                page['facet']['request'] = json.dumps(facet)
            return page

    result = await read(CategoryReader({0: [row(1, segmentUuids=[category])]}, 1), segment_uuid=category)
    assert result.browser_evidence['catalog_scan']['segment_uuid'] == category
    with pytest.raises(ValueError, match='Category mismatch'):
        await read(CategoryReader({0: [row(1)]}, 1), segment_uuid=category)


def test_explicit_loyalty_discount_keeps_reference_price_but_unknown_terms_do_not():
    product = row(1)
    product['priceData']['old'] = {'value': 15000}
    product['rankedLabels'] = {'required': [{'text': 'По карте'}]}
    store = Store(id='37PB', name='Пятёрочка', address=ADDRESS)
    actual = parse_offer(product, store, now())
    assert actual.requires_loyalty and actual.price_rub == 50 and actual.regular_price_rub == 150
    product.pop('rankedLabels')
    reference = parse_offer(product, store, now())
    assert reference.price_is_reference_only and reference.regular_price_rub is None


def test_scoped_pagination_requires_exact_branch():
    with pytest.raises(ValueError):
        PromotionScanRequest(source='dixy', page_offset=80)


@pytest.mark.asyncio
async def test_bad_publisher_row_does_not_hide_other_products():
    invalid = row(1, dateStart="неизвестно")
    result = await read(Reader({0: [invalid, row(2)]}, 2))
    assert len(result.offers) == 1
    assert result.browser_evidence['catalog_scan']['unsupported_rows'] == 1


def test_advertised_discount_only_seeds_a_bounded_native_check():
    from grocery.deal_watch import dixy_followup
    product = row(1)
    product['priceData']['old'] = {'value': 15000}
    reference = parse_offer(product, Store(id='1', name='Дикси', address=ADDRESS), now(), source='dixy')
    assert reference.price_is_reference_only
    report = {'offers': [reference.model_dump()]}
    request = dixy_followup(report, 25, 20, 0)
    assert request['sources'] == ['dixy'] and request['max_requests'] == 20 and request['budget_seconds'] == 25
    assert dixy_followup(report, 10, 20, 0) is None
    assert dixy_followup(report, 25, 5, 0) is None
