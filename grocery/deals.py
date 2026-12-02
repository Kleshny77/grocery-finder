"""Bounded sequential category collection, current cross-chain savings and variety."""
import re
import asyncio
import time
from collections import defaultdict

from .models import SearchRequest, SourceResult, Offer
from .ranking import rank, relevance
from .market import deal_key, fresh
from .progress import current_progress
from .budget import Budget, current_budget, source_deadline


def category(name):
    for label, pattern in [('Сладкое', r'шоколад|зефир|пастил|мармелад|конфет|печень|морожен|пудинг'),
        ('Молочные продукты', r'творог|йогурт|молоко|кефир|сыр\b'),
        ('Мясо и птица', r'индей|куриц|курин|говя|свин|филе|пельмен'),
        ('Рыба и морепродукты', r'тунец|лосось|рыба|кревет|минтай|треск'),
        ('Овощи, фрукты и ягоды', r'ягод|малин|клубник|черник|овощ|томат|огурец|яблок|банан'),
        ('Напитки', r'напиток|кола|cola|лимонад|вода|чай|кофе'),
        ('Бакалея', r'крупа|греч|овсян|макарон|рис\b|фасол')]:
        if re.search(pattern, name.lower()): return label
    return 'Прочее'


def shortlist(comparison, purpose, limit):
    groups = comparison['groups']
    eligible = ('nearby_catalog', 'address_catalog', 'nearby_confirmed', 'delivery_confirmed')
    unique = {}
    excluded = 0
    for group in eligible:
        for offer in groups[group]:
            o = offer if isinstance(offer, Offer) else Offer.model_validate(offer)
            cat = category(o.name)
            if not fresh(o):
                excluded += 1
                continue
            if purpose == 'daily' and re.search(r'пельмен|сливочное масло|шоколад|конфет|печень|зефир', o.name.lower()):
                continue
            if purpose in {'sweets', 'gifts'} and cat != 'Сладкое':
                continue
            key = (group, deal_key(o))
            prior = unique.get(key)
            if prior is None or o.price_rub < prior.price_rub:
                unique[key] = o
    buckets = defaultdict(list)
    def score(o):
        m = o.metrics.get('market', {})
        saving = m.get('saving_vs_other_chain_percent')
        # A seller's old price is explicitly weaker evidence than a current rival price.
        seller = 100 * (1 - o.price_rub / o.regular_price_rub) if o.regular_price_rub and o.regular_price_rub > o.price_rub else 0
        nutrition = o.metrics.get('nutrition_score') or 0
        return (0 if saving is not None and saving > 0 else 2 if saving is not None and saving < 0 else 1,
                -(saving or 0), -nutrition if purpose in {'daily', 'sweets'} else 0, -seller, o.price_rub)
    for o in unique.values():
        buckets[category(o.name)].append(o)
    for rows in buckets.values(): rows.sort(key=score)
    ordered = []
    # Round-robin categories prevents 50 chocolate variants crowding out food.
    while buckets and len(ordered) < limit:
        for cat in list(buckets):
            if len(ordered) >= limit: break
            o = buckets[cat].pop(0)
            m = o.metrics.get('market', {})
            reasons = []
            if (m.get('saving_vs_other_chain_rub') or 0) > 0:
                reasons.append('Дешевле найденного точного совпадения в другой сети')
            elif (m.get('saving_vs_other_chain_rub') or 0) < 0:
                reasons.append('Есть более дешёвое совпадение в другой сети')
            else:
                reasons.append('Выгода относительно других сетей не подтверждена')
            if purpose in {'daily', 'sweets'}:
                reasons.append('КБЖУ учитывается там, где есть сопоставимая маркировка')
            ordered.append({**o.model_dump(), 'category': cat, 'reasons': reasons,
                'seller_discount_percent': round(100 * (1-o.price_rub/o.regular_price_rub), 1)
                    if o.regular_price_rub and o.regular_price_rub > o.price_rub else None})
            if not buckets[cat]: del buckets[cat]
    return {'deals': ordered, 'deal_categories': sorted({r['category'] for r in ordered}),
            'purpose': purpose, 'expired_observations_excluded': excluded,
            'deals_note': 'Ограниченная подборка по указанным запросам и сетям, не весь рынок. '
                'Процент продавца отделён от текущих цен конкурентов; неизвестные КБЖУ не дополнены.'}


async def collect(engine, request):
    progress = current_progress.get()
    # One shared transport/browser lane for the entire batch; no spawned workers.
    async with engine.search_lock:
        engine.transport.cache.clear()
        _, sources = engine._requested_sources(request)
        results = defaultdict(list)
        attempts = []
        deadline = time.monotonic() + request.budget_seconds - 2
        stopped = False
        stop_reason = None
        queries = list(dict.fromkeys(request.queries))
        total = len(queries) * len(sources)
        for query in queries:
            req = SearchRequest.model_validate({**request.model_dump(), 'query': query, 'match_queries': []})
            for index, source in enumerate(sources):
                budget=current_budget.get()
                if budget and budget.used >= budget.limit:stopped=True;stop_reason='request_limit';break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stopped = True
                    stop_reason='time_limit'
                    break
                if progress is not None:
                    progress.update(phase='reading_categories', total_tasks=total,
                        completed_tasks=len(attempts), current_query=query, current_source=source)
                # Reserve a turn for every following chain before spending leftovers on another query.
                left = len(sources) - index
                seconds = remaining / left
                child = Budget(max(1, (budget.limit - budget.used) // left), parent=budget) if budget else None
                token = current_budget.set(child)
                timer = source_deadline.set(asyncio.get_running_loop().time() + seconds)
                try:
                    result = await asyncio.wait_for(engine.run_source(source, req), timeout=seconds)
                except asyncio.CancelledError:
                    stopped=True
                    stop_reason='user_cancelled' if progress and progress.get('cancel_requested') else 'time_limit'
                    result=SourceResult(source=source,status='partial',read_method='access_check',error_code='user_cancelled' if progress and progress.get('cancel_requested') else 'time_limit',message='Подборка остановлена.')
                except asyncio.TimeoutError:
                    result = SourceResult(source=source, status='error', error_code='source_time_limit',
                        message='Истёк лимит времени подборки; этот каталог не прочитан.')
                finally:
                    source_deadline.reset(timer)
                    current_budget.reset(token)
                limited = bool(child and child.exhausted) or bool(result.browser_evidence.get('channel_limited')) or result.error_code in {'source_time_limit','request_budget','time_limit'}
                # Relevance is checked per query before combining categories.
                result = result.model_copy(deep=True)
                result.offers = [o for o in result.offers if relevance(o, req)]
                results[source].append(result)
                attempts.append({'query': query, 'source': source, 'status': result.status,
                    'offers': len(result.offers), 'truncated': result.truncated, 'limited': limited,
                    'requests_used': child.used if child else None,
                    'observed_at': result.observed_at, 'error_code': result.error_code})
                if stopped: break
            if stopped: break
        combined = []
        for source, readings in results.items():
            offers = {}
            for r in readings:
                for o in r.offers:
                    key = (o.id, o.name, o.amount, o.amount_unit, o.price_basis, o.sales_channel,
                           o.store.id if o.store else '', o.requires_loyalty)
                    if key not in offers or o.observed_at > offers[key].observed_at: offers[key] = o
            good = [r for r in readings if r.status in {'ok', 'partial'} and r.read_method != 'access_check']
            combined.append(SourceResult(source=source, status='partial' if good else readings[-1].status,
                offers=list(offers.values()), stores=[s for r in readings for s in r.stores],
                truncated=True, read_method=good[-1].read_method if good else readings[-1].read_method,
                browser_evidence={'category_attempts':[a for a in attempts if a['source']==source],
                    'pagination':[p for r in readings for p in r.browser_evidence.get('pagination',[])],
                    'collection_budget_seconds':request.budget_seconds, 'collection_stopped_by_budget':stop_reason in {'time_limit','request_limit'},'stop_reason':stop_reason},
                observed_at=readings[-1].observed_at,
                message='Частичная подборка по категориям; результаты каждого запроса указаны отдельно.'))
        req = SearchRequest.model_validate({**request.model_dump(), 'match_queries': queries})
        search_id = engine._save_snapshot(req, combined)
        response = engine._comparison(req, combined, search_id)
        response.update(category_queries=queries, category_attempts=attempts,
                        searched_sources=list(results), full_market=False,
                        collection_budget_seconds=request.budget_seconds,
                        tasks_not_completed=max(0,total-len(attempts)) + sum(a['limited'] for a in attempts),
                        collection_stopped_by_budget=stop_reason in {'time_limit','request_limit'},stop_reason=stop_reason)
        return response
