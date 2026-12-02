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

PAGE_SIZE=40


def validated_page(data,store_id,offset,seen):
    rows=data.get('items');p=data.get('pagination') or {}
    if not isinstance(rows,list) or len(rows)>PAGE_SIZE or p.get('offset')!=offset:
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
                    data=await asyncio.wait_for(reader.post('/webgate/v2/goods/search',{
                        'term':'','pagination':{'limit':PAGE_SIZE,'offset':offset},'sort':{'order':'asc','type':'price'},
                        'includeAdultGoods':False,'storeCode':store.id,'storeType':st,'catalogType':'1'}),max(.1,deadline-time.monotonic()))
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
