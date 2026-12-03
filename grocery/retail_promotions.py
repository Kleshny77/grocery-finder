"""Read published offers for explicitly mapped branches, never the whole chain's price."""
import asyncio
import json
from pathlib import Path

import httpx

from .budget import BudgetExceeded
from .edadeal import EdadealStoreReader
from .models import SourceResult, Store, now
from .normalize import distance


class BranchPromotions(EdadealStoreReader):
    background_http = True

    def __init__(self, transport):
        super().__init__(transport)
        config = json.loads(Path(__file__).with_name('retail-promotions-stores.json').read_text())[self.id]
        self.retailer = config['retailer_uuid']
        self.branches = config['stores']

    async def search(self, req):
        loc = req.location
        selected = []
        for row in self.branches:
            metres = distance(loc.latitude, loc.longitude, row['latitude'], row['longitude'])
            if metres <= loc.radius_m:
                store = Store(id=row['id'], name=self.name, address=row['address'],
                    latitude=row['latitude'], longitude=row['longitude'], distance_m=metres)
                selected.append((store, None if row.get('mapping_issue') else row.get('shop_uuid')))
        selected.sort(key=lambda pair: pair[0].distance_m)
        gate = asyncio.Semaphore(2)

        async def read(store, shop_uuid):
            if not shop_uuid:
                return None, 'unmapped'
            async with gate:
                try:
                    result = await self.read_store_catalog(req, store.id, shop_uuid, store.address,
                        retailer=self.retailer, source=self.id, store_name=self.name)
                    if result.status not in {'ok','partial'}:
                        return None, 'unavailable'
                    return result, 'offers' if result.offers else 'no_matches'
                except BudgetExceeded:
                    return None, 'not_checked'
                except (httpx.HTTPError, KeyError, TypeError, ValueError):
                    return None, 'unavailable'

        results = await asyncio.gather(*(read(*pair) for pair in selected))
        good = [result for result, _ in results if result is not None]
        branches = []
        for (store, _), (result, state) in zip(selected, results):
            branch = dict(store_id=store.id, address=store.address, distance_m=store.distance_m,
                          state=state, sales_channel='edadeal')
            if result is not None:
                branch.update(published_search_total=result.browser_evidence.get('catalog_search_total'),
                              offers_count=len(result.offers), observed_at=result.observed_at)
            branches.append(branch)
        return SourceResult(source=self.id, status='partial' if good else 'error' if selected else 'unsupported_region',
            read_method='api' if good else 'access_check', observed_at=now(),
            offers=[offer for result in good for offer in result.offers],
            stores=[store for store, _ in selected],
            truncated=len(good) < len(selected) or any(result.truncated for result in good),
            message=f'Едадил: прочитаны опубликованные предложения {len(good)} из {len(selected)} найденных филиалов {self.name}. '
                    'Это ограниченный каталог, не весь ассортимент. Остатки неизвестны; филиалы без привязки показаны отдельно.',
            browser_evidence={'catalog_channel': 'edadeal', 'scope': 'published_promotions', 'branches': branches})


class AvoskaPromotions(BranchPromotions):
    id, name = 'avoska', 'Авоська'


class DobryninskyPromotions(BranchPromotions):
    id, name = 'dobryninsky', 'Добрынинский'


class DixyPromotions(BranchPromotions):
    id, name = 'dixy', 'Дикси'


class AvokadoPromotions(BranchPromotions):
    id, name = 'avokado', 'Авокадо'


class PerekrestokPromotions(BranchPromotions):
    id, name = 'perekrestok', 'Перекрёсток'
