"""Recalculate a published walk from its verified branch quotes and walking matrix."""
from collections import defaultdict
from functools import lru_cache
from itertools import combinations
from html import escape
from urllib.parse import urlencode
from datetime import datetime
from zoneinfo import ZoneInfo

from .wishlist import key_of, matches_selected_deal
from .discounts import checkout_prices
from .offer_state import catalog_availability_observation, catalog_order_unavailable


def product(o):
    return o['source'], str(o.get('catalog_product_id') or o['id'])


def routes(data, choices):
    selected = defaultdict(list)
    latest = {}
    for row in choices:
        offer = row.get('selected_offer') or row['original']
        selected[product(offer)].append(offer)
        if row.get('current'):
            latest[key_of(row['current'])] = row['current']
    groups = defaultdict(list)
    purchase_totals = {}
    for row in data['quotes']:
        o = row
        fresh = latest.get(key_of(o))
        if fresh and fresh['observed_at'] > o['observed_at']:
            o = {**o, **fresh, 'photo': o.get('photo'), 'uid': o['uid']}
        if o.get('availability') == 'unavailable' or o.get('stock') == 0:
            continue
        if catalog_order_unavailable(catalog_availability_observation(o)):
            continue
        if not (0 < o['price_rub'] <= (o.get('regular_price_rub') or 0) / 2):
            continue
        quote = checkout_prices(o, 1)
        if quote['total_rub'] is None:
            continue
        if any(matches_selected_deal(base, o) for base in selected[product(o)]):
            groups[row['stop']].append(o)
            purchase_totals[id(o)] = quote['total_rub']
    matrix = data['matrix']
    @lru_cache(None)
    def path(group, end):
        rem = tuple(i for i in group if i != end)
        if not rem:
            return matrix[0][end], (end,)
        return min((m + matrix[i][end], seq + (end,)) for i in rem for m,seq in [path(rem,i)])
    best = {}
    scores = {}
    for n in range(1, min(6, len(groups)) + 1):
        for stops in combinations(sorted(groups), n):
            metres, order = min((m + matrix[i][0], seq) for i in stops for m,seq in [path(stops,i)])
            if metres > 6500: continue
            items = {}
            for i in order:
                for o in groups[i]:
                    prior = items.get(o['uid'])
                    if prior is None or purchase_totals[id(o)] < purchase_totals[id(prior[1])]:
                        items[o['uid']] = (i,o)
            if len({i for i,_ in items.values()}) != n: continue
            new = sum(o['source']=='magnit' and o['id'] in data['today'] for _,o in items.values())
            cash = round(sum(purchase_totals[id(o)] for _,o in items.values()), 2)
            coords = [data['coords'][i] for i in (0,*order,0)]
            for mode,limit in [('short',2000),('main',4800),('long',6500)]:
                if metres > limit: continue
                score = (new if mode!='short' else 0,len(items),-metres,-cash)
                if mode in scores and scores[mode]>=score: continue
                scores[mode]=score
                best[mode]=dict(m=metres,n=len(items),cash=cash,new=new,url='https://yandex.ru/maps/213/moscow/?'+urlencode(dict(mode='routes',rtt='pd',rtext='~'.join(f'{y:.7f},{x:.7f}' for x,y in coords))),stops=[dict(store=groups[i][0]['store'],items=[o for j,o in items.values() if i==j]) for i in order])
    return best


def render(template, data, choices):
    plans = routes(data,choices)
    def rub(v): return f'{v:,.2f}'.replace(',',' ').replace('.',',')
    text = []
    for mode,title in [('main','Основная прогулка'),('short','До 2 км пешком'),('long','Длинная прогулка')]:
        if mode not in plans: continue
        r=plans[mode]
        text.append(f'<section id="{mode}"><h2>{title}</h2><p>{rub(r["m"]/1000)} км пешком · остановок {len(r["stops"])} · товаров {r["n"]} · <b>{rub(r["cash"])} ₽</b></p><a href="{escape(r["url"],quote=True)}">Открыть пеший маршрут</a>')
        for idx,stop in enumerate(r['stops'],1):
            s=stop['store']
            text.append(f'<h3>{idx}. {escape(s["name"])} · {escape(s["address"])}</h3><ul>')
            for o in sorted(stop['items'],key=lambda o:(o['id'] not in data['today'],o['price_rub'])):
                photo=escape(o.get('photo') or '',quote=True)
                img=f'<a href="{photo}"><img src="{photo}" loading="lazy" alt=""></a>' if photo else ''
                stamp=datetime.fromisoformat(o['observed_at']).astimezone(ZoneInfo('Europe/Moscow'))
                note=' · по карте' if o.get('requires_loyalty') else ''
                if 'pickup' in o.get('sales_channel',''):note+=' · самовывоз'
                text.append(f'<li>{img}<div>{escape(o["name"])}<br><b>{rub(o["price_rub"])} ₽</b> <small>−{100*(1-o["price_rub"]/o["regular_price_rub"]):.1f}% · было {rub(o["regular_price_rub"])} ₽{note} · {stamp:%d.%m %H:%M}</small></div></li>')
            text.append('</ul>')
        text.append('</section>')
    return template.replace('<!--wishlist-routes-->', ''.join(text) or '<p>Подтверждённых выбранных акций для прогулки пока нет.</p>')
