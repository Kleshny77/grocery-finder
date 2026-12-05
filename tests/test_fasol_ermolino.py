from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from grocery.fasol import Fasol, active_period, parse_product
from grocery.ermolino import parse_reference, product_links
from grocery.models import SearchRequest, Store, now
from grocery.engine import source_entry


@pytest.mark.asyncio
async def test_fasol_directory_resolves_current_moscow_id():
    async def get_json(url, **kwargs):
        if url.endswith('/cities'):
            return {'success': True, 'data': [{'id': 75, 'name': 'Щёлково'}, {'id': 76, 'name': 'Москва'}]}
        assert url.endswith('/stores') and kwargs['params'] == {'city': 76}
        return {'success': True, 'data': [{'id': 478, 'name': 'Измайловский б-р, 3А'}]}

    def webpage(request):
        return httpx.Response(200, text='API_KEY:"public123"')

    async with httpx.AsyncClient(transport=httpx.MockTransport(webpage)) as http:
        assert await Fasol(SimpleNamespace(http=http, json=get_json)).directory() == [
            {'id': 478, 'name': 'Измайловский б-р, 3А'}]


def test_fasol_expired_and_other_district_prices_cannot_be_used():
    campaign = dict(requested_district=6, start_date='2020-01-01T00:00:00Z', end_date='2099-01-01T00:00:00Z')
    store = Store(id='483', name='Фасоль', address='Измайловский б-р 3А', distance_m=1855)
    product = dict(id=1, article=1, name='Творог 280г', slug='tvorog', packing={'size':1,'type':'шт'},
                   stocks=[{'prices_per_unit':{'price':125}}])
    offer = parse_product(product, store, 6, campaign, now())
    assert offer.price_rub == 125 and offer.unit_price == 446.43
    assert offer.sales_channel == 'fasol_promotions' and offer.source != 'metro'
    assert offer.price_context_method == 'official_district_membership_promotions'
    assert offer.price_valid_until == campaign['end_date']
    assert offer.stock is None and offer.availability == 'unknown'
    assert parse_product(product, store, 7, campaign, now()) is None
    assert parse_product(product, store, 6, dict(campaign,end_date='2021-01-01T00:00:00Z'), now()) is None
    assert not active_period({}, datetime.now(timezone.utc))
    assert parse_product(dict(product,packing={'size':1,'type':'кг'}),store,6,campaign,now()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('last_id,expected_total', [(90,91), (89,90)])
async def test_fasol_district_campaign_deduplicates_before_counting(last_id, expected_total):
    async def get_json(url, **kwargs):
        variables = kwargs['json']['variables']
        assert variables['districtId'] == 6 and variables['size'] == 90
        ids = range(90) if variables['from'] == 0 else [last_id]
        page = dict(id='campaign', start_date='2020-01-01T00:00:00Z', end_date='2099-01-01T00:00:00Z',
                    total=91, products=[dict(id=str(sku)) for sku in ids])
        return {'data': {'fasolCategory': page}}

    catalog = await Fasol(SimpleNamespace(json=get_json)).catalog(6)
    assert catalog['pages_read'] == 2 and catalog['unique_rows'] == expected_total
    assert catalog['duplicate_rows'] == 91 - expected_total
    assert catalog['truncated'] == (expected_total < 91)


@pytest.mark.asyncio
async def test_fasol_incomplete_promotion_page_does_not_confirm_no_matches(monkeypatch):
    row = dict(id=483, districtId=6, name='Тестовая, 9', coordinates={'latitude':55.8,'longitude':37.7})
    async def directory(self):
        return [row]

    async def get_json(url, **kwargs):
        return {'data': {'fasolCategory': dict(id=12,total=44,products=[],
            start_date='2020-01-01T00:00:00Z',end_date='2099-01-01T00:00:00Z')}}

    monkeypatch.setattr(Fasol, 'directory', directory)
    req = SearchRequest(query='шоколад',location={'latitude':55.8,'longitude':37.7,'radius_m':100})
    result = await Fasol(SimpleNamespace(json=get_json)).search(req)
    assert result.error_code == 'published_window_incomplete' and result.read_method == 'access_check'
    assert not result.offers and result.browser_evidence['branches'][0]['state'] == 'unavailable'
    campaign, = result.browser_evidence['campaigns']
    assert campaign['total'] == 44 and campaign['unique_rows'] == 0


def test_ermolino_reference_keeps_missing_price_and_fiber_unknown():
    html = '''<h1>Творог, 5%, 180 г</h1><table class="productszoom__infotable">
    <tr><td>Белки (г/100г):</td><td>16 г</td></tr>
    <tr><td>Энергетическая ценность (ккал/кДж/100г):</td><td>121 ккал / 507 кДж</td></tr></table>'''
    row = parse_reference(html, 'https://www.ermolino-produkty.ru/tvorog.htm', now())
    assert row['price_rub'] is None and row['store_context_verified'] is False
    assert row['nutrition']['kcal'] == 121 and row['nutrition']['protein'] == 16
    assert row['nutrition']['fiber'] is None and row['nutrition']['basis'] == '100g'
    assert row['amount'] == 180
    assert parse_reference('<h1>Новости</h1>', 'https://www.ermolino-produkty.ru/news.htm', now()) is None
    assert not product_links('<div class="searchresults__item"><a href="https://elsewhere.example/tvorog.htm">')


def test_brand_reference_does_not_count_as_a_connected_price_catalog():
    info = dict(id='ermolino', name='Ермолино', implemented=True, catalog_implemented=False,
                kind='brand_reference', access_mode='api')
    check = dict(status='partial', read_method='api', offer_count=0,
                 browser_evidence={'hidden_price_count': 2})
    row = source_entry(info, check, provider_present=True)
    assert row['readiness'] == 'reference_only'
    assert not row['catalog_received'] and not row['independent_catalog_source']
    assert not row['home_offers_verified']
