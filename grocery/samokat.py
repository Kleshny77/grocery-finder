"""Native catalog bound to the retailer's selected address and showcase."""
from .background_worker import BackgroundCatalogWorker
from .models import Nutrition, Offer, SourceResult, now
from .normalize import clean, distance, finalize_offer, number
from .ranking import normalized_address, relevance


def selected_context(context, expected):
    coords=context.get('coordinates') or {}
    lat,lon=number(coords.get('lat')),number(coords.get('lon'))
    if lat is None or lon is None:return None
    for address in context.get('addresses') or []:
        text=', '.join(str(address.get(k) or '') for k in ('city','street','house'))
        alat,alon=number(address.get('lat')),number(address.get('lon'))
        if (normalized_address(text)==normalized_address(expected) and alat is not None and alon is not None
                and distance(lat,lon,alat,alon)<=3):
            stores=[s for s in context.get('showcases',[]) if s.get('type')=='MINIMARKET' and s.get('storeId') and s.get('showcaseId')]
            if len(stores)==1:return text,stores[0]['showcaseId'],stores[0]['storeId']
    return None


def parse_product(product,address,basis='unknown',label_url=None):
    if product.get('type')!='PRODUCT' or not product.get('id') or not product.get('slug'):return None
    price=number((product.get('prices') or {}).get('current'))
    if price is None or price<=0:return None
    a=product.get('attributes') or {}; nutrition=Nutrition()
    if basis in {'100g','100ml'} and label_url:
        nutrition=Nutrition(basis=basis,kcal=number(a.get('kilocalories')),protein=number(a.get('protein')),
            fat=number(a.get('fats')),carbs=number(a.get('carbohydrates')),
            evidence='Текущий переключатель карточки Самоката: '+basis+'; '+label_url)
    old=number((product.get('prices') or {}).get('old'))
    return finalize_offer(Offer(id=product['id'],source='samokat',name=clean(product.get('name')),
        price_rub=price/100,regular_price_rub=old/100 if old else None,
        url='https://samokat.ru/product/'+product['slug'],nutrition=nutrition,
        fulfillment='delivery_candidate',catalog_context_verified=True,catalog_verified_address=address,
        availability='unavailable' if product.get('quantity')==0 else 'unknown',stock=None,
        observed_at=now(),evidence_urls=['https://api-web.samokat.ru/search/products'],
        warnings=['Каталог выбранного дома. Количество в интерфейсе не считается точным складским остатком.']))


class Samokat(BackgroundCatalogWorker):
    id,name,worker_name='samokat','Самокат','samokat'

    async def read_catalog(self,req):
        selected=selected_context(await self.read({'action':'context'}),req.location.address)
        if not selected:
            return SourceResult(source=self.id,status='partial',read_method='access_check',
                message='Самокат не подтвердил выбранный дом и связанный с ним каталог.')
        address,showcase,store=selected
        data=await self.read({'action':'search','showcase':showcase,'query':req.query})
        offers,skipped,labels=[],0,0;limit=min(req.per_source_limit,40)
        observed=now()
        for group in data.get('result') or []:
            if group.get('showcaseId')!=showcase:continue
            for product in (group.get('items') or [])[:limit]:
                offer=parse_product(product,address)
                if offer and relevance(offer,req):
                    if labels<1:
                        label=await self.read({'action':'label','showcase':showcase,'slug':product['slug']},timeout=30)
                        basis={'В 100 граммах':'100g','В 100 миллилитрах':'100ml'}.get(clean(label.get('label')),'unknown')
                        current=selected_context(await self.read({'action':'context'}),req.location.address)
                        if current!=selected:skipped+=1;continue
                        offer=parse_product(product,address,basis,label.get('url'))
                        labels+=1
                    offer.observed_at=observed
                    offers.append(offer)
        return SourceResult(source=self.id,status='ok' if offers else 'partial',offers=offers,
            read_method='native_browser',truncated=True,browser_evidence={'transport':'headless_camoufox_api',
            'selected_address':address,'showcase_id':showcase,'store_id':store,'context_failures':skipped,'nutrition_cards':labels},
            message=f'Прямой адресный каталог Самоката: {address}. До {limit} результатов поиска; '
                f'КБЖУ проверяются максимум у одной карточки ({labels}). Условия оформления и точный остаток неизвестны.')
