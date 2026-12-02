"""Branch-specific Chizhik promotions published on Edadeal."""
import asyncio
import json
from pathlib import Path

import httpx

from .edadeal import EdadealStoreReader
from .models import SourceResult, Store
from .normalize import distance


RETAILER = "816306d7-3f81-4379-b130-22280a50b3a3"
# Identified through current offer maps; every use revalidates the shop card and filters.
BRANCHES = tuple((x['shopUuid'], x['address'], x['lat'], x['lon']) for x in
    json.loads(Path(__file__).with_name('chizhik-stores.json').read_text()))



class ChizhikPromos(EdadealStoreReader):
    id, name = "chizhik", "Чижик"
    background_http = True

    async def search(self, req):
        loc = req.location
        stores = sorted((Store(id=uid, name=self.name, address=address, latitude=lat, longitude=lon,
                               distance_m=distance(loc.latitude, loc.longitude, lat, lon))
                         for uid, address, lat, lon in BRANCHES), key=lambda store: store.distance_m)
        nearby = [store for store in stores if store.distance_m <= loc.radius_m]
        if not nearby:
            first = stores[0]
            return SourceResult(source=self.id, status="unsupported_region", stores=[first],
                message=f"В выбранном радиусе нет подключённых каталогов акций Чижика. Ближайший из подключённых — {first.address}, {first.distance_m} м по прямой. Каталог доставки не подключён.")

        async def read(store):
            try:
                result = await self.read_store_catalog(req, store.id, store.id, store.address,
                    retailer=RETAILER, source=self.id, store_name=self.name)
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                return None
            return result if result.status == "partial" else None

        results = await asyncio.gather(*(read(store) for store in nearby))
        checked = [result for result in results if result is not None]
        branches = [{"store_id": store.id, "address": store.address, "distance_m": store.distance_m,
                     "state": ("unavailable" if result is None else "offers" if result.offers else "no_matches")}
                    for store, result in zip(nearby, results)]
        message = (f"Едадил вернул акции для {len(checked)} из {len(nearby)} выбранных магазинов Чижика. "
                   "Полный ассортимент, остатки и каталог доставки неизвестны.")
        return SourceResult(source=self.id, status="partial" if checked else "error",
            offers=[offer for result in checked for offer in result.offers],
            stores=[store for result in checked for store in result.stores], message=message,
            truncated=len(checked) < len(nearby) or any(result.truncated for result in checked),
            browser_evidence={"catalog_channel": "edadeal", "scope": "published_promotions", "branches": branches})
