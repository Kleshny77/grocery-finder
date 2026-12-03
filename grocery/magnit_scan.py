"""Bounded, keyword-free native catalog paging; no claim of shelf completeness."""
import asyncio
import time
from collections import Counter
from .models import SourceResult,Offer,now
from .providers import Magnit,store_model,magnit_regular_price,magnit_multibuy_badge
from .discounts import checkout_prices
from .live_product import parse_branch
from .budget import current_budget
from .field_feedback import FieldFeedback
from .catalog_progress import CatalogProgress
from .deep_catalog import CatalogSnapshots, branch_matches
from .catalog_generations import CatalogGenerations, STRUCTURAL_FAILURES
from .offer_state import evidence_age

PAGE_SIZE=40
SORT = {'order':'asc','type':'price'}
SNAPSHOT_SORTS = {'price':SORT, 'popularity':{'order':'desc','type':'popularity'}}
CHANNEL = 'magnit_in_store'
UNVERSIONED_RESUME_SECONDS = 900


async def native_page(reader, store, store_type, offset, *, sort=SORT):
    return await reader.post('/webgate/v2/goods/search', {
        'term':'','pagination':{'limit':PAGE_SIZE,'offset':offset},'sort':sort,
        'includeAdultGoods':False,'storeCode':store.id,'storeType':store_type,'catalogType':'1'})


def snapshot_row(raw, store, store_type, observed_at=None):
    sku = str(raw['id'])
    result = parse_branch(raw,sku,store,store_type,observed_at=observed_at) if not raw.get('isForAdults') else {'status':'excluded_adult','offer':None}
    offer = result.get('offer')
    nutrition = (offer or {}).get('nutrition') or {}
    if offer:
        offer = {key:value for key,value in offer.items() if key not in {'observed_at','metrics'}}
    category = raw.get('categoryId')
    if category is None and isinstance(raw.get('category'),dict):
        category = raw['category'].get('id')
    return {'sku':sku,'name':(offer or {}).get('name') or result.get('product_name'),
            'price_state':result['status'],'offer':offer,
            'availability':result.get('availability', 'unknown'),
            'stock_observed_at':result.get('stock_observed_at'),
            'stock_evidence':result.get('stock_evidence'),
            'known_nutrition':nutrition.get('basis') in {'100g','100ml'} and
                any(nutrition.get(k) is not None for k in ('kcal','protein','fat','carbs','fiber')),
            'category_ids':[str(category)] if isinstance(category,(int,str)) and str(category) else []}


async def scan_snapshot(reader, depth, request, candidates, deadline):
    if len(candidates) != 1:
        return {'status':'error','stop_reason':'branch_context_unverified','source':'magnit'}
    store, store_type = candidates[0]
    snapshots = CatalogSnapshots(depth.path)
    generations = CatalogGenerations(snapshots)
    selected = store.model_dump()
    ident = request.snapshot_id
    offset = request.page_offset
    sort = SNAPSHOT_SORTS[request.snapshot_sort]
    if ident:
        try:
            context = snapshots.context(ident)
            if not branch_matches(context['store'],selected) or context['channel']!=CHANNEL or context['sort']!=sort:
                raise ValueError('snapshot_context_changed')
            manifest = snapshots.manifest(ident)
            publication = generations.status(ident)
            decision = publication['snapshot_decision']
            if decision:
                return {'status':'complete','source':'magnit','snapshot':manifest | publication,
                        'stop_reason':decision['reason']}
            age = evidence_age(context['started_at'])
            if not context['source_revision'] and (age is None or not 0 <= age <= UNVERSIONED_RESUME_SECONDS):
                reason = 'unversioned_continuation_expired'
                generations.finish_snapshot(ident, reason)
                return {'status':'complete','source':'magnit','snapshot':manifest | generations.status(ident),
                        'stop_reason':reason}
            reported_total = manifest['reported_total']
            next_offset = manifest['next_unread_offset']
            if offset != next_offset:
                saved = snapshots.page(ident, offset)
                if saved and next_offset is not None and len(saved['rows']) == PAGE_SIZE:
                    offset = next_offset
                else:
                    return {'status':'complete','source':'magnit','snapshot':manifest | publication,
                            'stop_reason':'no_unread_window_at_cursor'}
        except ValueError as error:
            return {'status':'error','stop_reason':str(error),'source':'magnit'}
    else:
        ident = snapshots.start('magnit',selected,CHANNEL,sort,PAGE_SIZE)
        reported_total = None
    error = None
    for _ in range(request.max_pages):
        budget = current_budget.get()
        if time.monotonic() >= deadline or (budget and budget.exhausted):
            error = 'budget'
            break
        try:
            data = await asyncio.wait_for(native_page(reader,store,store_type,offset,sort=sort),
                                          max(.1,deadline-time.monotonic()))
            rows, following, total = validated_page(data,store.id,offset,set())
            if reported_total is not None and total != reported_total:
                raise ValueError('catalog_total_changed')
            reported_total = total
            stamp = now()
            snapshots.record(ident,store=selected,channel=CHANNEL,offset=offset,total=total,
                             next_offset=following,rows=[snapshot_row(row,store,store_type,stamp) for row in rows],
                             observed_at=stamp)
            if following is None:
                break
            offset = following
        except Exception as exc:
            error = str(exc) if isinstance(exc,ValueError) else type(exc).__name__
            break
    manifest = snapshots.manifest(ident)
    if manifest['reached_tail'] or error in STRUCTURAL_FAILURES:
        generations.finish_snapshot(ident, error)
    return {'status':'complete','source':'magnit','scope':'published_catalog_evidence',
            'snapshot':manifest | generations.status(ident),'stop_reason':error}


def validated_page(data,store_id,offset,seen):
    if not isinstance(data, dict) or not isinstance(data.get('pagination'), dict):
        raise ValueError('catalog_schema_invalid')
    rows=data.get('items');p=data['pagination']
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('catalog_schema_invalid')
    if len(rows)>PAGE_SIZE or p.get('offset')!=offset:
        raise ValueError('page_context_mismatch')
    ids=[str(r.get('id') or '') for r in rows]
    if any(not i.isdigit() for i in ids) or any(str(r.get('storeCode'))!=store_id for r in rows):
        raise ValueError('store_context_mismatch')
    if any(str(r.get('catalogType'))!='1' for r in rows):raise ValueError('catalog_mode_mismatch')
    if len(ids)!=len(set(ids)) or set(ids)&seen:raise ValueError('repeated_page')
    has_more=p.get('hasMore');next_offset=p.get('nextOffset') if has_more is True else None
    if not isinstance(has_more,bool):raise ValueError('invalid_continuation')
    total=p.get('totalCount')
    if not isinstance(total,int) or total<offset+len(rows):raise ValueError('invalid_total')
    fixed_window = p.get('limit') == PAGE_SIZE and offset % PAGE_SIZE == 0
    if has_more:
        if not rows or type(next_offset) is not int:
            raise ValueError('invalid_continuation')
        # Some store feeds return fewer rows than the requested window and
        # add the difference to nextOffset. Resume at the adjacent window
        # instead. Any unreturned rows remain visible as a coverage gap.
        skipped = PAGE_SIZE - len(rows)
        if fixed_window and skipped and next_offset == offset + PAGE_SIZE + skipped and offset + PAGE_SIZE < total:
            next_offset = offset + PAGE_SIZE
        elif next_offset != offset + len(rows):
            raise ValueError('invalid_continuation')
    elif offset+len(rows)<total and not (fixed_window and total<=offset+PAGE_SIZE):
        raise ValueError('incomplete_tail')
    return rows,next_offset,total


def active_promotion(row):
    return (row.get('promotion') or {}).get('isPromotion') is True and magnit_regular_price(row) is not None


async def scan_magnit(engine,request):
    from .promotion_scan import save_report
    reader=Magnit(engine.transport);deadline=time.monotonic()+request.budget_seconds-3
    offers=[];checks=[];stores=[];stop=None;next_store=request.store_offset
    depth = CatalogProgress(engine.transport.runtime)
    async with engine.search_lock:
        raw,locator_partial=await reader.store_payload(request)
        candidates={}
        for r in raw:
            code=str((r.get('externalId') or {}).get('storeCode') or '');st=reader.OFFLINE_TYPES.get(r.get('storeTypeV2'))
            pos=r.get('coordinates') or {}
            if not code or not st or request.store_ids and code not in request.store_ids:continue
            store=store_model(code,reader.FORMAT_NAMES.get(r.get('storeTypeV2'),'Магнит'),r.get('address'),pos.get('latitude'),pos.get('longitude'),request)
            if store.distance_m is not None and store.distance_m<=request.location.radius_m:candidates[code]=(store,st)
        candidates=sorted(candidates.values(),key=lambda x:(x[0].distance_m,x[0].id))
        if request.record_snapshot:
            return await scan_snapshot(reader,depth,request,candidates,deadline)
        paused_stores = set(request.skip_store_ids)
        for index,(store,st) in enumerate(candidates[request.store_offset:],request.store_offset):
            if len(checks) >= request.max_stores:
                break
            if store.id in paused_stores:
                next_store = index + 1
                continue
            if time.monotonic()>=deadline:stop='budget';break
            branch_started=time.monotonic();offset=request.page_offset;seen=set();counts=Counter();pages=0;total=None;error=None;completed=False
            saved = depth.saved_boundary('magnit',store.model_dump(),'magnit_in_store','',offset) if offset else None
            prior = set(saved['ids']) if saved else set()
            reported_total = saved.get('total') if saved else None
            gaps = []
            for _ in range(request.max_pages):
                budget=current_budget.get()
                if time.monotonic()>=deadline or budget and budget.exhausted:stop='budget';break
                try:
                    data=await asyncio.wait_for(native_page(reader,store,st,offset),max(.1,deadline-time.monotonic()))
                    rows,nxt,new_total=validated_page(data,store.id,offset,prior|seen)
                    if reported_total is not None and new_total!=reported_total:
                        raise ValueError('catalog_total_changed')
                    reported_total=total=new_total
                    seen.update(str(r['id']) for r in rows);pages+=1
                    unreturned=(nxt if nxt is not None else total)-offset-len(rows)
                    counts['unreturned_rows']+=unreturned
                    if unreturned:
                        gaps.append({'offset':offset,'returned':len(rows),'unreturned':unreturned})
                    bundle_reads = 0
                    for r in rows:
                        counts['catalog_rows_read']+=1
                        if r.get('isForAdults'):counts['adult_rows_excluded']+=1;continue
                        verified_bundle = None
                        sku = str(r['id'])
                        if magnit_multibuy_badge(r):
                            if bundle_reads >= 3 or time.monotonic() >= deadline or (budget and budget.exhausted):
                                counts['multibuy_needs_detail']+=1
                                continue
                            bundle_reads += 1
                            try:
                                url = f'https://magnit.ru/webgate/v2/goods/{sku}/stores/{store.id}'
                                detail = await asyncio.wait_for(engine.transport.json(url,
                                    params={'storetype':st,'catalogtype':'1'}), max(.1,deadline-time.monotonic()))
                                detail_offer = parse_branch(detail,sku,store,st)['offer']
                                if detail_offer:
                                    verified_bundle = Offer.model_validate(detail_offer).quantity_promotion
                            except (TimeoutError, ValueError):
                                pass
                            except Exception:
                                counts['multibuy_detail_failed']+=1
                                continue
                            if verified_bundle is None:
                                counts['multibuy_unverified']+=1
                                continue
                        elif not active_promotion(r):
                            counts['without_active_discount']+=1
                            continue
                        parsed=parse_branch(r,sku,store,st,verified_bundle=verified_bundle)
                        if not parsed['offer']:counts[parsed['status']]+=1;continue
                        o=Offer.model_validate(parsed['offer'])
                        listing = ['https://magnit.ru/webgate/v2/goods/search']
                        o.evidence_urls = listing + o.evidence_urls if verified_bundle else listing
                        o.price_context_method='native_store_listing'
                        o.metrics['catalog_read']={'offset':offset,'query':'','detail_checked':verified_bundle is not None,'store_type':st}
                        o.warnings.append('Цена списка каталога конкретного филиала; перед прогулкой нужна точечная проверка карточки. Наличие на полке не проверено.')
                        offers.append(o);counts['priced_discounts']+=1
                        if (checkout_prices(parsed['offer'],1)['best_discount_percent'] or 0)>=50:
                            counts['discounts_50_plus']+=1
                    if nxt is None:completed=True;offset=None;break
                    offset=nxt
                except Exception as exc:
                    error=str(exc) if isinstance(exc,ValueError) else type(exc).__name__;break
            pass_state=depth.record('magnit',store.model_dump(),'magnit_in_store','',seen,offset=request.page_offset,next_offset=offset,total=total,complete=completed,error=error,elapsed=time.monotonic()-branch_started,pages_read=pages,page_gaps=gaps)
            scan={'complete':pass_state['complete'],'tail_complete':completed,'next_offset':offset,
                  'start_offset':request.page_offset,'pages_read':pages,'catalog_total_reported':total,
                  'unique_rows_read':len(seen),'stop_reason':error,'read_counts':dict(counts)}
            if gaps:scan['incomplete_windows']=gaps
            checks.append({'store_id':store.id,'address':store.address,'state':'offers' if counts['priced_discounts'] else 'read_no_discounts' if pages else 'unavailable',
                           'sales_channel':'magnit_in_store','observed_at':now(),'scan':scan})
            stores.append(store);next_store=index+1
            if stop:break
        feedback=FieldFeedback(engine.transport.runtime);feedback.decorate(offers)
        result=SourceResult(source='magnit',status='partial' if any(c['scan']['pages_read'] for c in checks) else 'error',
            offers=offers,stores=stores,read_method='api',truncated=True,
            browser_evidence={'scope':'native_catalog_pages','branches':checks},
            message='Все категории без поисковых слов, ограниченный диапазон страниц. Полнота физического ассортимента и остаток не подтверждены.')
        engine.coverage_journal.record(request,result);engine.price_history.record(request,result)
    report={'status':'complete','source':'magnit','sales_channel':'magnit_in_store','scope':'native_catalog_pages',
            'full_assortment':False,'full_market':False,'known_branches':len(candidates),'branches_checked':sum(c['scan']['pages_read']>0 for c in checks),
            'completed_promotion_feeds':sum(c['scan']['complete'] for c in checks),'payable_offers':len(offers),
            'branches':checks,'offers':[o.model_dump() for o in offers],'next_store_offset':next_store if next_store<len(candidates) else None,
            'stop_reason':stop,'locator_partial':locator_partial,'observed_at':now()}
    save_report(engine.transport.runtime,'magnit',report)
    return report
