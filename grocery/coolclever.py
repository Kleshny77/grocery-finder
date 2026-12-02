"""Anonymous native catalogs of selected CoolClever shops; no account or orders."""
import asyncio
import json
from pathlib import Path
import httpx
from .budget import BudgetClient
from .models import Offer, SourceResult, Store, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance

BASE = 'https://www.coolclever.ru'
API = BASE + '/apiCC/'
LOCATION_PROOFS = json.loads(Path(__file__).with_name('coolclever-locations.json').read_text())


def location_proof(raw):
    """Use a reviewed storefront only while the native branch identity is unchanged."""
    coords = raw.get('coords') or {}
    lat, lon = number(coords.get('lat')), number(coords.get('lng'))
    for proof in LOCATION_PROOFS:
        if (str(raw.get('id')) == proof['store_id'] and lat is not None and lon is not None and
                normalized_address(raw.get('fullAddress')) == normalized_address(proof['native_address']) and
                distance(lat, lon, proof['native_latitude'], proof['native_longitude']) <= 5):
            return proof
    return None


def shop_model(raw, req):
    coords = raw.get('coords') or {}
    lat, lon = number(coords.get('lat')), number(coords.get('lng'))
    if lat is None or lon is None or not raw.get('id') or not raw.get('fullAddress'):
        raise ValueError('Incomplete shop identity')
    proof = location_proof(raw)
    if proof:
        lat, lon = proof['latitude'], proof['longitude']
    return Store(id=str(raw['id']), name='КуулКлевер / Мясновъ', address=clean(raw['fullAddress']),
        latitude=lat, longitude=lon, distance_m=distance(req.location.latitude, req.location.longitude, lat, lon))


def verify_selection(data, store):
    basket = data.get('basket') or {}
    selected = basket.get('tt') or {}
    coords = selected.get('coords') or {}
    lat, lon = number(coords.get('lat')), number(coords.get('lng'))
    # A corrected storefront must still be selected by the exact native identity,
    # including its original coordinates; proximity alone is insufficient.
    corrected = next((p for p in LOCATION_PROOFS if p['store_id'] == store.id and
        store.latitude == p['latitude'] and store.longitude == p['longitude']), None)
    if corrected:
        if location_proof(selected) != corrected:
            raise ValueError('Reviewed branch location no longer matches catalog')
        lat, lon = corrected['latitude'], corrected['longitude']
    if (not data.get('success') or str(selected.get('id')) != store.id or
            normalized_address(selected.get('fullAddress')) != normalized_address(store.address) or
            lat is None or lon is None or distance(lat, lon, store.latitude, store.longitude) > 80 or
            (basket.get('delivery') or {}).get('isDelivery') is not False):
        raise ValueError('Unverified selected branch')


def parse_product(row, store, observed):
    data = row.get('dataPrice') or {}
    price = number(data.get('price'))
    # Variable-weight display prices require a separate verified unit contract.
    if (row.get('isAlco') or not row.get('active') or not row.get('id') or not row.get('name') or
            data.get('measure') != 'шт' or number(data.get('unit')) != 1 or
            data.get('conditionPrice') or (row.get('dataPack') or {}).get('isPack') or
            price is None or price <= 0):
        return None
    proof = next((p for p in LOCATION_PROOFS if p['store_id'] == store.id and
        store.latitude == p['latitude'] and store.longitude == p['longitude']), None)
    location_urls = proof['source_urls'] if proof else []
    location_notes = [proof['note']] if proof else []
    return finalize_offer(Offer(id=store.id+':'+str(row['id']), catalog_product_id=str(row['id']),
        source='coolclever', sales_channel='direct', name=clean(row['name']), price_rub=price,
        store=store, store_context_verified=True, fulfillment='pickup', availability='unknown',
        observed_at=observed, url=BASE+'/catalog/product/'+row['translit'],
        evidence_urls=[API+'data/shops', API+'basket', API+'catalog/search', *location_urls],
        warnings=['Каталог самовывоза выбранного филиала. Цена кассы, физический остаток и КБЖУ не подтверждены.', *location_notes]))


class CoolClever:
    id, name = 'coolclever', 'КуулКлевер / Мясновъ'
    background_http = True
    def __init__(self, transport):self.t=transport

    def client(self):
        return BudgetClient(base_url=API, timeout=15, headers={'x-app-platform':'web','Accept':'application/json'})

    async def get(self, client, route, params=None):
        r=await client.get(route, params=params);r.raise_for_status();data=r.json()
        if data.get('success') is not True:raise ValueError('Catalog response failed')
        return data

    async def search(self, req):
        async with self.client() as locator:
            # The native map itself requests this page size; complete Moscow region list.
            data=await self.get(locator,'data/shops',{'itemsPerPage':1000,'region':77,
                'lat':req.location.latitude,'lon':req.location.longitude})
        rows=data.get('shops')
        if not isinstance(rows,list) or (data.get('pager') or {}).get('totalCount',1001)>len(rows):
            raise ValueError('Incomplete shop locator')
        stores=sorted((shop_model(s,req) for s in rows),key=lambda s:s.distance_m)
        stores=[s for s in stores if s.distance_m<=req.location.radius_m]
        if not stores:return SourceResult(source=self.id,status='unsupported_region',message='В официальном списке КуулКлевер нет филиалов в выбранном радиусе.')
        sem=asyncio.Semaphore(2)
        async def read(store):
            async with sem:
                try:
                    async with self.client() as client:
                        # Each branch gets its own anonymous session, unrelated to the user's cart.
                        r=await client.post('basket/setup',json={'point':'catalog','isDelivery':False,
                            'shopId':int(store.id),'userTt':False});r.raise_for_status()
                        verify_selection(r.json(),store)
                        offers={};page=1;limited=True;skipped=0;rows_read=0
                        while page<=5:
                            data=await self.get(client,'catalog/search',{'query':req.query,'itemsPerPage':24,'currentPage':page})
                            products=(data.get('result') or {}).get('products')
                            if not isinstance(products,list):raise ValueError('No product list')
                            stamp=now();pager=data.get('pager') or {};rows_read+=len(products)
                            if pager.get('currentPage') != page:raise ValueError('Search ignored pagination')
                            for row in products:
                                offer=parse_product(row,store,stamp)
                                if offer and relevance(offer,req):offers[offer.id]=offer
                                if offer is None:skipped+=1
                            limited=page<number(pager.get('totalPages') or 1)
                            if not limited or len(offers)>=req.per_source_limit:break
                            page+=1
                        verify_selection(await self.get(client,'basket'),store)
                        return list(offers.values())[:req.per_source_limit],limited or len(offers)>req.per_source_limit,skipped,rows_read
                except (httpx.HTTPError,ValueError,TypeError,KeyError):return None
        results=await asyncio.gather(*(read(s) for s in stores));offers=[];branches=[];truncated=False
        for store,result in zip(stores,results):
            branch={'store_id':store.id,'address':store.address,'distance_m':store.distance_m}
            if result is None:branch.update(state='unavailable',reason='Цены выбранного магазина не подтверждены');truncated=True
            else:
                found,limited,skipped,rows_read=result;offers.extend(found);truncated|=limited or skipped>0
                branch.update(state='offers' if found else 'no_matches',offers_count=len(found),
                    truncated=limited,excluded_unit_or_condition_count=skipped,rows_read=rows_read)
            branches.append(branch)
        checked=sum(r is not None for r in results)
        return SourceResult(source=self.id,status='partial' if checked else 'error',offers=offers,stores=stores,
            truncated=truncated,browser_evidence={'catalog_channel':'direct','scope':'selected_store_pickup',
                'branches':branches,'locator_total':len(rows)},message=
                f'КуулКлевер: каталог самовывоза прочитан для {checked} из {len(stores)} филиалов в радиусе. '
                'Фасованные товары, до 120 строк поиска на филиал; весовые и условные цены исключены. '
                'Кассовая цена и физический остаток неизвестны.')
