"""Walking route through explicitly selected basket stores; no ordering/checkout."""
from itertools import permutations
from typing import Literal
import math
import httpx
from pydantic import BaseModel, Field
from .market import deal_key, fresh, price_row
from .ranking import rank, access_group
from .zones import location_for
from .purchase_mode import PurchaseMode,purchase_mode_issue
from .discounts import checkout_prices

FOOT_ROUTER = 'https://routing.openstreetmap.de/routed-foot'


class BasketItem(BaseModel):
    source: str
    offer_id: str
    store_id: str
    sales_channel: str = 'direct'


class WalkRequest(BaseModel):
    items: list[BasketItem] = Field(min_length=1, max_length=20)
    max_distance_m: int = Field(default=8000, ge=200, le=30000)
    return_home: bool = True
    start_zone: Literal['home', 'pokra'] = 'home'
    purchase_mode: PurchaseMode = 'store_or_pickup'


async def walk(engine, search_id, request, client=None):
    snapshot = engine._get_snapshot(search_id)
    from datetime import datetime, timezone
    from .field_feedback import FieldFeedback, route_item_issue, route_store_issues
    from .store_hours import route_access
    from .route_geometry import MAX_APPROACH_METRES, walking_snap_distances
    feedback = FieldFeedback(engine.transport.runtime)
    states = feedback.states()
    as_of = datetime.now(timezone.utc)
    affected = route_store_issues(states, as_of)
    chosen = {}
    request_prices = {}
    for ref in request.items:
        raw = [o.model_copy(deep=True) for r in snapshot.results for o in r.offers
            if o.source == ref.source and o.id == ref.offer_id and o.store and o.store.id == ref.store_id
            and o.sales_channel == ref.sales_channel]
        ranked = rank(raw, snapshot.request)
        options = ranked['groups']['nearby_catalog'] + ranked['groups']['nearby_confirmed']
        options = [o for o in options if fresh(o, 300) and o.store.latitude is not None and o.store.longitude is not None]
        if not options: raise ValueError('Выбранная покупка не имеет свежей цены в подтверждённом ближайшем магазине.')
        options = [o for o in options if not route_item_issue(o, feedback.for_offer(o, states), affected, as_of)]
        if not options: raise ValueError('В этом филиале есть свежие расхождения с ценниками или полкой. Для выбранной покупки нужна проверка на месте.')
        options = [o for o in options if not purchase_mode_issue(o.model_dump(), request.purchase_mode)]
        if not options: raise ValueError('Для выбранной позиции нет подтверждённой цены нужного способа покупки.')
        options = [o for o in options if route_access(o.source,o.store.model_dump())['status']!='restricted']
        if not options: raise ValueError('Общедоступный вход в этот магазин не подтверждён.')
        amounts = {id(o):checkout_prices(o.model_dump(),snapshot.request.quantity,
                    allow_loyalty=snapshot.request.allow_loyalty) for o in options}
        options = [o for o in options if amounts[id(o)]['total_rub'] is not None]
        if not options: raise ValueError('Цена для выбранного количества не подтверждена.')
        o = min(options, key=lambda o: o.price_rub)
        key = deal_key(o)
        if key not in chosen or o.price_rub < chosen[key].price_rub:
            chosen[key] = o
            request_prices[key] = amounts[id(o)]
    if request.purchase_mode == 'in_store':
        from .route_validation import verify_magnit
        candidates = []
        for index,(key,offer) in enumerate(chosen.items()):
            if offer.source != 'magnit':
                continue
            saved = offer.model_dump()
            if offer.applied_min_quantity:
                saved.update(price_rub=request_prices[key]['single_unit_rub'], regular_price_rub=None,
                             requires_loyalty=False, applied_min_quantity=None)
            candidates.append({'id':str(index),'offer':saved,'quantity':snapshot.request.quantity})
        proofs = await verify_magnit(engine.transport, candidates)
        if any('reason' in proof for proof in proofs.values()):
            raise ValueError('Перепроверка карточки и поиска филиала не подтвердила часть выбранных условий.')
    stores = {(o.source, o.store.id): o.store for o in chosen.values()}
    if len(stores) > 6: raise ValueError('За один маршрут можно выбрать до шести магазинов.')
    origin = location_for(request.start_zone)
    nodes = [{'latitude': origin.latitude, 'longitude': origin.longitude, 'address': origin.address}]
    nodes += [s.model_dump() for s in stores.values()]
    coords = ';'.join(f"{n['longitude']},{n['latitude']}" for n in nodes)
    owned = client is None
    client = client or httpx.AsyncClient(timeout=20, headers={'User-Agent': 'PersonalGroceryFinder/1.0'})
    try:
        response = await client.get(FOOT_ROUTER + '/table/v1/foot/' + coords, params={'annotations': 'distance'})
        response.raise_for_status()
        data = response.json()
        if data.get('code') != 'Ok': raise ValueError('Нет пешеходной матрицы')
        if any(metres is not None and metres > MAX_APPROACH_METRES for metres in walking_snap_distances(data,len(nodes))):
            raise ValueError('Пешеходный подход к магазину не подтверждён')
        matrix = data['distances']
        def length(order):
            path = (0,) + order + ((0,) if request.return_home else ())
            legs = [matrix[a][b] for a,b in zip(path,path[1:])]
            return sum(legs) if all(v is not None and math.isfinite(v) and v >= 0 for v in legs) else float('inf')
        order = min(permutations(range(1, len(nodes))), key=length)
        if not math.isfinite(length(order)): raise ValueError('Пешеходный путь не найден')
        path = (0,) + order + ((0,) if request.return_home else ())
        coords = ';'.join(f"{nodes[i]['longitude']},{nodes[i]['latitude']}" for i in path)
        response = await client.get(FOOT_ROUTER + '/route/v1/foot/' + coords,
                                    params={'geometries':'geojson','overview':'simplified'})
        response.raise_for_status()
        data = response.json()
        if data.get('code') != 'Ok' or not data.get('routes'): raise ValueError('Нет пешеходного маршрута')
        route = data['routes'][0]
        metres = route['distance']
        if not math.isfinite(metres) or metres < 0: raise ValueError('Неверная длина маршрута')
        selected_stores = list(stores)
        stops = []
        for index in order:
            source, code = selected_stores[index-1]
            purchases = [{**price_row(o),'purchase_quote':request_prices[key]}
                         for key,o in chosen.items() if o.source == source and o.store.id == code]
            stops.append({'source': source, 'store': nodes[index], 'items': purchases,
                'purchase_mode': 'online_pickup' if any('pickup' in p['sales_channel'] for p in purchases) else 'store_catalog',
                'stock_guaranteed': False})
        rtext = '~'.join(f"{nodes[i]['latitude']},{nodes[i]['longitude']}" for i in path)
        return {'status': 'ok' if metres <= request.max_distance_m else 'over_budget',
            'distance_m': metres, 'duration_seconds': route.get('duration'), 'distance_kind': 'walking',
            'max_distance_m': request.max_distance_m, 'stops': stops, 'origin': nodes[0],
            'geometry': route.get('geometry'), 'map_url': 'https://yandex.ru/maps/?mode=routes&rtt=pd&rtext=' + rtext,
            'note': 'Все выбранные покупки включены; повторы одного товара объединены. Наличие к приходу неизвестно.'}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        return {'status': 'routing_unavailable', 'distance_m': None, 'distance_kind': 'unknown',
                'message': 'Пешеходный маршрут сейчас не получен; расстояние по прямой не подставлено.'}
    finally:
        if owned: await client.aclose()
