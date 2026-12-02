import asyncio
from types import SimpleNamespace

from grocery.models import SearchRequest, SourceResult
from grocery.retail_promotions import AvoskaPromotions


def test_avokado_uses_its_three_mapped_catalogs_and_keeps_the_map_candidate_unmapped():
    from grocery.retail_promotions import AvokadoPromotions
    provider=AvokadoPromotions(SimpleNamespace(http=None))
    seen=[]
    async def read(req,code,shop,address,**kwargs):
        seen.append((code,shop,address,kwargs))
        return SourceResult(source='avokado',status='partial',offers=[])
    provider.read_store_catalog=read
    result=asyncio.run(provider.search(SearchRequest(query='молоко')))
    assert len(seen)==3
    assert all(x[3]['source']=='avokado' and x[3]['retailer']==provider.retailer for x in seen)
    assert {x[2] for x in seen}=={'Москва, Монтажная улица, 9с1','Москва, Советская улица, 80, стр. 10','Москва, Борисовская улица, 18'}
    branches=result.browser_evidence['branches']
    assert sum(b['state']=='unmapped' for b in branches)==1
    assert sum(b['state']=='no_matches' for b in branches)==3
    assert result.truncated


def test_missing_branch_mapping_and_failed_read_are_not_empty_assortments():
    provider = AvoskaPromotions(SimpleNamespace(http=None))
    provider.branches = [
        dict(id=str(i), shop_uuid=uid, address=f'Адрес {i}', latitude=55.81, longitude=37.76)
        for i, uid in enumerate(['ok', 'blocked', None])]

    async def read(req, code, shop, address, **kwargs):
        if shop == 'blocked':
            raise ValueError('The response did not retain the selected shop')
        return SourceResult(source='avoska', status='partial', offers=[])

    provider.read_store_catalog = read
    result = asyncio.run(provider.search(SearchRequest(query='творог')))
    assert [r['state'] for r in result.browser_evidence['branches']] == ['no_matches', 'unavailable', 'unmapped']
    assert result.truncated
    assert result.browser_evidence['scope'] == 'published_promotions'
    assert not result.offers


def test_faraway_branch_is_not_used_as_local_fallback():
    provider = AvoskaPromotions(SimpleNamespace(http=None))
    result = asyncio.run(provider.search(SearchRequest(query='творог', location={'radius_m':100})))
    assert result.status == 'unsupported_region'
    assert not result.stores
    assert not result.offers


def test_perekrestok_backup_does_not_guess_native_ids_from_nearby_addresses():
    from grocery.retail_promotions import PerekrestokPromotions
    provider=PerekrestokPromotions(SimpleNamespace(http=None))
    assert len(provider.branches)==10
    assert len({r['shop_uuid'] for r in provider.branches})==10
    uncertain=[r for r in provider.branches if r['address'] in {'Москва, Тюменский проезд, 3, корп. 1','Москва, 3-я Парковая улица, 24'}]
    assert len(uncertain)==2 and all(r['id']=='edadeal:'+r['shop_uuid'] for r in uncertain)
    assert next(r for r in provider.branches if r['id']=='998')['address']=='Москва, 3-я Парковая улица, 57'


def test_dixy_does_not_substitute_a_price_for_an_ambiguous_address():
    from grocery.retail_promotions import DixyPromotions
    provider = DixyPromotions(SimpleNamespace(http=None))
    provider.branches = [dict(id='ambiguous', address='Москва, спорный адрес',
        latitude=55.81, longitude=37.76, shop_uuid='unverified', mapping_issue='two matching stores')]
    result = asyncio.run(provider.search(SearchRequest(query='творог')))
    assert not result.offers
    assert all(r['state'] == 'unmapped' for r in result.browser_evidence['branches'])


def test_dixy_fallback_keeps_its_own_network_name_and_channel():
    from grocery.eda import MultiCatalog
    from grocery.models import Offer, Store
    class Direct:
        name = 'Дикси'
        async def search(self, req):
            raise ValueError('blocked')
    class Backup:
        async def search(self, req):
            return SourceResult(source='dixy', status='partial', offers=[Offer(id='sku', source='dixy',
                name='Творог 180 г', price_rub=70, sales_channel='edadeal',
                store=Store(id='shop',name='Дикси',address='Щёлковское шоссе, 6'), store_context_verified=True)])
    result = asyncio.run(MultiCatalog('dixy', Direct(), None, Backup()).search(SearchRequest(query='творог')))
    assert result.offers[0].sales_channel == 'edadeal'
    assert 'Дикси' in result.message and 'Пятёрочки' not in result.message
    assert result.browser_evidence['direct_status'] == 'error'
