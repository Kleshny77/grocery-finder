"""Use only disclosed, exact K&B prices carrying the selected shop number."""
import asyncio
import time
from .background_worker import BackgroundCatalogWorker
from .models import Offer, SourceResult, Store, now
from .normalize import amount_from_name, clean, distance, finalize_offer, number
from .ranking import relevance, normalized_address
from .transport import NetworkBlocked


def offer_from_row(row, store, selected, observed):
    price = number(row.get('price'))
    if not price or price <= 0 or not selected.get('shopNum') or str(row.get('shopNum')) != str(selected.get('shopNum')):
        return None
    url = row.get('url') or ''
    if not url.startswith('/catalog/') or url.startswith('//'):
        return None
    amount, unit = amount_from_name(clean(row.get('amount')))
    return finalize_offer(Offer(id=store.id+':'+str(row['id']),catalog_product_id=str(row['id']),source='krasnoe_beloe',name=clean(row.get('name')),
        amount=amount,amount_unit=unit,price_rub=price,url='https://krasnoeibeloe.ru'+url,
        store=store,store_context_verified=True,fulfillment='pickup',observed_at=observed,
        stock=None,availability='unknown',
        evidence_urls=['https://krasnoeibeloe.ru/api/cities/878/shops/','https://krasnoeibeloe.ru/api/products/get-data/'],
        warnings=['Точная цена из ответа выбранного магазина. Нераскрытые цены исключены; КБЖУ неизвестны.']))


class KrasnoeBeloe(BackgroundCatalogWorker):
    id, name, worker_name = 'krasnoe_beloe','Красное & Белое','kb'
    background_http = True

    async def search(self, req):
        from .kb_mobile import KBMobile
        # The mobile API gives both an explicit hidden-price flag and per-shop
        # price rows. Do not start the much heavier legacy browser on every
        # missing price; a hidden price is not a transport failure.
        return await KBMobile(self.t).search(req)

    async def read_catalog(self, req):
        deadline=min(time.monotonic()+65,getattr(self,'catalog_deadline',float('inf')))
        directory = await self.read({'action':'stores'})
        stores, offers, failures, hidden, contexts = [], [], [], 0, []
        for raw in directory.get('shops') or []:
            lat, lon = number(raw.get('lat')), number(raw.get('lng'))
            if lat is None or lon is None: continue
            meters = distance(req.location.latitude,req.location.longitude,lat,lon)
            if meters > req.location.radius_m: continue
            store = Store(id=str(raw['id']),name=self.name,address=clean(raw.get('address')),
                latitude=lat,longitude=lon,distance_m=meters)
            stores.append(store)
        stores.sort(key=lambda store:store.distance_m)
        checked=0
        stopped_reason='Достигнут лимит времени; каталог не прочитан в этом поиске'
        for store in stores:
            context={'store_id':store.id,'address':store.address,'distance_m':store.distance_m,
                'state':'not_checked','matched':0,'rows':0}
            contexts.append(context)
            if time.monotonic()+3>=deadline:
                context['reason']=stopped_reason
                continue
            try:
                data = await self.read({'action':'search','shop_id':store.id,'query':req.query},timeout=min(30,deadline-time.monotonic()))
                selected = data.get('selected') or {}
                if str(selected.get('id')) != store.id or normalized_address(selected.get('address')) != normalized_address(store.address):
                    failures.append(store.id);context.update(state='unavailable',reason='Ответ не подтвердил выбранный филиал');continue
                if data.get('price_error'):
                    failures.append(store.id)
                    context.update(state='unavailable',reason='Сервис цен вернул пустой ответ; это не отсутствие товара и не нулевая цена')
                    deadline=0;stopped_reason='Обход остановлен после пустого ответа сервиса цен'
                    continue
                checked+=1
                count, seen, concealed = 0, set(), 0
                for row in data.get('products') or []:
                    if row.get('id') in seen: continue
                    seen.add(row.get('id'))
                    offer = offer_from_row(row,store,selected,now())
                    if not offer:
                        hidden += 1;concealed+=1;continue
                    if relevance(offer,req): offers.append(offer);count += 1
                context.update(state='offers' if count else 'prices_hidden' if concealed else 'no_matches',matched=count,rows=len(data.get('products') or []))
            except asyncio.TimeoutError:
                # The pipe may still contain this branch's late reply. Do not
                # send another selection and accidentally consume that reply.
                failures.append(store.id);context.update(state='unavailable',reason='Истекло время ответа')
                deadline=0
                stopped_reason='Обход остановлен после тайм-аута предыдущего филиала'
            except NetworkBlocked:
                failures.append(store.id);context.update(state='unavailable',reason='Сайт не дал прочитать каталог')
                deadline=0
                stopped_reason='Обход остановлен после ошибки чтения предыдущего филиала'
        return SourceResult(source=self.id,status='partial' if checked else 'error' if stores else 'unsupported_region',offers=offers,
            stores=stores,read_method='native_browser',truncated=True,
            browser_evidence={'transport':'headless_camoufox_api','hidden_price_count':hidden,
                'failed_stores':failures,'branches':contexts},
            message=f'Каталог К&Б прочитан для {checked} из {len(stores)} магазинов в радиусе; первая страница поиска. '
                f'Строк без раскрытой точной цены: {hidden}. Нулевая цена означает отсутствие данных, не бесплатный товар. '
                'КБЖУ и физический остаток не подтверждены.' + (f' Не ответили филиалы: {len(failures)}.' if failures else ''))
