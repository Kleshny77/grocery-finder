"""Native pickup fallback with independent directory and per-item branch checks."""
from .background_worker import BackgroundCatalogWorker
from .models import SourceResult, now
from .normalize import distance, number
from .ranking import normalized_address, relevance
from .lenta import parse_product, search_window
from .transport import NetworkBlocked


def match_native_store(rows,store,aliases):
    matches=[]
    codes={str(x).lstrip('0') for x in aliases}
    for row in rows:
        coordinates=row.get('coordinates') or {}
        lat,lon=number(coordinates.get('latitude')),number(coordinates.get('longitude'))
        if (str(row.get('alias','')).lstrip('0') in codes and 'PICKUP' in row.get('features',[])
                and normalized_address(row.get('addressFull'))==normalized_address(store.address)
                and lat is not None and lon is not None and store.latitude is not None and store.longitude is not None
                and distance(lat,lon,store.latitude,store.longitude)<=30 and row.get('id')):
            matches.append(row)
    return matches[0] if len(matches)==1 else None


def parse_native_product(raw,store,native,stamp,query):
    prices,features=raw.get('prices') or {},raw.get('features') or {}
    units,limit=raw.get('units') or {},raw.get('saleLimit') or {}
    if (str(raw.get('storeId')).lstrip('0')!=str(native['alias']).lstrip('0')
            or features.get('isWeight') or features.get('isPersonalPrice') or features.get('isAdult')
            or prices.get('isQuantPrice') or prices.get('isSubscriptionPrice')
            or prices.get('isPromoactionPrice') and not prices.get('isLoyaltyCardPrice')
            or units.get('saleUnit')!='шт' or number(units.get('saleUnitQuantity'))!=1
            or number(limit.get('minSaleQuantity')) not in (None,1)
            or number(limit.get('foldQuantity')) not in (None,1)):
        return None
    cost=number(prices.get('cost'))
    if not cost or cost<=0 or cost!=number(prices.get('price')):return None
    adapted={**raw,'storeId':store.id,'prices':{**prices,'price':cost,'priceRegular':prices.get('costRegular')}}
    offer=parse_product(adapted,store,stamp,query)
    if offer:
        offer.evidence_urls=['https://lenta.com/api-gateway/v1/stores/pickup/search',
            'https://lenta.com/api-gateway/v1/delivery/mode/set','https://lenta.com/api-gateway/v1/catalog/items']
        offer.warnings.append('Каталог сайта: выбран нативный магазин '+str(native['id'])+'; код филиала проверен в каждом товаре. Только первая страница поиска.')
    return offer


class LentaNative(BackgroundCatalogWorker):
    id,name,worker_name='lenta','Лента','lenta'

    def __init__(self,transport,targets):
        super().__init__(transport);self.targets=targets

    async def read_catalog(self,req):
        directory=await self.read({'action':'stores'})
        offers,stores,branches=[],[],[]
        for store,aliases in self.targets:
            branch=dict(store_id=store.id,address=store.address,state='unmapped',sales_channel='lenta_online_pickup')
            branches.append(branch)
            native=match_native_store(directory.get('items',[]),store,aliases)
            if native is None:continue
            stores.append(store)
            try:
                selected=await self.read({'action':'select','store_id':native['id']})
                if selected.get('storeId')!=native['id'] or selected.get('type')!='pickup':
                    branch['state']='context_mismatch';continue
                data=await self.read({'action':'search','query':req.query,'limit':min(req.per_source_limit,40)})
                stamp=now();rows=data.get('items')
                if not isinstance(rows,list):raise NetworkBlocked('Missing items')
                wrong=sum(str(r.get('storeId')).lstrip('0')!=str(native['alias']).lstrip('0') for r in rows)
                found=[o for r in rows if (o:=parse_native_product(r,store,native,stamp,req.query)) and relevance(o,req)]
                offers.extend(found)
                branch.update(state='offers' if found else 'context_mismatch' if wrong else 'no_matches',
                    native_store_id=native['id'],native_alias=native['alias'],observed_at=stamp,
                    offers=len(found),rows_read=len(rows),total=data.get('total'),rejected_store_contexts=wrong,
                    search_window=search_window(rows,native['alias'],data.get('total') if not wrong else None))
            except NetworkBlocked:branch['state']='unavailable'
        return SourceResult(source=self.id,status='partial',offers=offers,stores=stores,truncated=True,
            read_method='native_browser',browser_evidence={'transport':'headless_camoufox_api','branches':branches},
            message='Нативный каталог онлайн-самовывоза Ленты: первая страница выбранных филиалов. Код в каждом товаре проверен; физический остаток и весь ассортимент не подтверждены.')
