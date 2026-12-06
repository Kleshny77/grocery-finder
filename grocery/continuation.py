"""Continue verified catalog slices and saved lookup manifests."""
import asyncio
import time
from uuid import uuid4
import httpx
from pydantic import BaseModel,Field
from .models import SearchRequest,SourceResult,Store
from .background_x5 import BackgroundX5
from .background_ozon import BackgroundOzon
from .dixy import Dixy, read_failure_details
from .dixy_native import DixyNative
from .lenta import Lenta
from .lenta_catalog import category_id as lenta_category_id, refresh_context as lenta_refresh_context
from .magnolia import Magnolia
from .bristol import Bristol
from .winelab import WinelabNative
from .amwine import Amwine
from .fixprice import FixPriceNative
from .kb_mobile import KBMobile, CatalogError as KBError
from .budget import BudgetExceeded
from .perekrestok import catalog_failure_evidence
from .perekrestok_continuation import PerekrestokContinuation
from .ranking import normalized_address
from .normalize import distance
from .shopping import reference_key
from .catalog_queue import (DIXY_PRICE_ACCESS_STOPS, DIXY_STORE_CHANNELS, can_retry_prices,
                            catalog_cooldown, completed_dixy_price_cursor, cursor_channel, cursor_in_sales_scope,
                            cursor_position, dixy_price_article, dixy_publisher_retry_after, dixy_retry_result,
                            price_retry_backoff, processed_ids, am_listing_progress,
                            saved_dixy_retry_selection,
                            bristol_cursor_scope, magnolia_cursor_scope, magnolia_refresh_due,
                            fixprice_cursor_scope, fixprice_progress, exact_branch_price_offers)
from .catalog_progress import CatalogProgress, observation_day
from .globus_queue import cursor_scope as globus_cursor_scope
from .perekrestok_progress import category_cursor_scope as perekrestok_cursor_scope
from .market import canonical_text
from .preferences import sales_scope_allowed

SUPPORTED_SOURCES = ('pyaterochka', 'ozon_fresh', 'dixy', 'perekrestok', 'lenta', 'magnolia', 'krasnoe_beloe', 'bristol', 'winelab', 'amwine', 'fixprice', 'globus')

class ContinueRequest(BaseModel):
    source:str
    store_id:str|None=None
    query:str|None=None
    max_pages:int=Field(default=1,ge=1,le=3)
    budget_seconds:int=Field(default=45,ge=10,le=90)
    yield_at_page_boundary:bool=False


def options(snapshot, *, refresh_magnolia=False, refresh_lenta=False):
    return [row for r in snapshot.results if not r.cache_hit for row in r.browser_evidence.get('pagination',[])
            if sales_scope_allowed(row['source'], cursor_channel(row))
            and (cursor_position(row,following=True) is not None
                 or refresh_magnolia and magnolia_cursor_scope(row)
                 or refresh_lenta and lenta_category_id(row) is not None)]


def same_cursor(a,b):
    def identity(state):
        value = (state['source'],(state.get('store') or {}).get('id'),state['query'],cursor_channel(state),
                normalized_address(state.get('selected_address')),state.get('kb_scope_key'),state.get('kb_manifest_day'),
                state.get('kb_selection_key'),state.get('am_internal_id') if state['source']=='amwine' else None)
        if state['source']=='amwine' and state.get('am_category'):
            value += (state['am_category'],)
        if state['source']=='fixprice':
            value += fixprice_cursor_scope(state)
        if (lenta_category := lenta_category_id(state)) is not None:
            value += (lenta_category,)
        return value + bristol_cursor_scope(state) + magnolia_cursor_scope(state) + globus_cursor_scope(state) + perekrestok_cursor_scope(state)
    return identity(a)==identity(b)


def same_branch(actual, expected):
    return (actual.id == expected.id
            and normalized_address(actual.address) == normalized_address(expected.address)
            and all(value is not None for value in (actual.latitude, actual.longitude, expected.latitude, expected.longitude))
            and distance(actual.latitude, actual.longitude, expected.latitude, expected.longitude) <= 30)


def same_winelab_branch(actual, expected, locator_only=False):
    # A verified native POS card may supply the locator's previously missing address.
    if locator_only and not expected.address and actual.address:
        expected = expected.model_copy(update={'address': actual.address})
    return bool(actual.address) and same_branch(actual, expected)


async def retry_prices(engine, queue_id, budget_seconds, *, repair_evidence=False, expected_last_attempt=None):
    from .dixy import INDEX_PAGE_SIZE
    from .progress import current_progress,save_progress
    async with engine.search_lock:
        queue=engine.catalog_queue
        try:
            row=queue.get(queue_id)
        except ValueError:
            return {'status':'cursor_expired'}
        if expected_last_attempt is not None and row['last_attempt'] != expected_last_attempt:
            return {'status':'cursor_already_advanced'}
        if not cursor_in_sales_scope(row):
            return {'status':'excluded_channel', 'message':'Канал сохранён в истории и исключён из чтения.'}
        progress=current_progress.get()
        mode = 'price_evidence_repair' if repair_evidence else 'price_retry'
        origin_key = mode+'_origin'
        previous=(progress or {}).get(origin_key)
        last_retry=row.get(mode) or {}
        origin=[row['last_attempt'],last_retry.get('checked_at')]
        if previous is not None and previous!=origin:
            if previous[0]==origin[0] and last_retry:
                return last_retry
            return {'status':'price_retry_state_changed'}
        state=row['state']
        unresolved = set(row.get('unresolved_ids',()))
        candidates = unresolved
        if repair_evidence:
            if not completed_dixy_price_cursor(row):
                return {'status':'price_repair_not_available'}
            queue.project_depth()
            missing = CatalogProgress(engine.transport.runtime).missing_price_evidence(
                row['source'],state['store'],cursor_channel(state),state['query'],state['read_at'])
            candidates = missing - unresolved
            if not candidates:
                return {'status':'price_repair_not_available'}
        elif not can_retry_prices(row):
            return {'status':'price_retry_not_available'}
        other = row.get('price_retry' if repair_evidence else 'price_evidence_repair') or {}
        shared_backoff = price_retry_backoff(other) if other.get('stop_reason') in DIXY_PRICE_ACCESS_STOPS else 0
        own_backoff = last_retry.get('retry_after',0) if repair_evidence else price_retry_backoff(last_retry)
        if (retry_after:=max(own_backoff,shared_backoff,queue.source_retry_after('dixy')))>time.time():
            return {'status':'backoff','retry_after':retry_after}
        saved = []
        if not repair_evidence:
            anchors, due, next_saved = saved_dixy_retry_selection(row,candidates,time.time())
            allow_index_retry = completed_dixy_price_cursor(row)
            legacy = candidates - anchors.keys() if allow_index_retry else set()
            reasons = row.get('unresolved_reasons') or {}
            expired_quote_due = any(reasons.get(sku)=='price_expired' for sku in due)
            if due and (expired_quote_due or not legacy or last_retry.get('retry_kind') != 'saved_articles'):
                saved = [anchors[sku] for sku in due[:INDEX_PAGE_SIZE]]
                candidates = {anchor['id'] for anchor in saved}
            elif legacy:
                candidates = legacy
            elif next_saved:
                return {'status':'backoff','retry_after':next_saved}
            else:
                return {'status':'price_retry_not_available'}
        if progress is not None and previous is None:
            progress[origin_key]=origin
            if save:=save_progress.get():
                save()

        request=SearchRequest.model_validate(row['request']).model_copy(update={
            'sources':['dixy'],'query':state['query'],'match_queries':[],'refresh':True,
        })
        offset=last_retry.get('new_index_position') or 0
        reader=(DixyNative(engine.transport,target_ids=[state['store']['id']])
                if cursor_channel(state)=='dixy_web_store' else Dixy(engine.transport))
        reader.continuation_state={**state,'next_offset':offset,'limit':INDEX_PAGE_SIZE}
        reader.price_retry_ids=candidates
        if saved:
            reader.price_retry_anchors=saved
        result = None
        started = time.time()
        try:
            result=await asyncio.wait_for(reader.search(request),max(5,budget_seconds-5))
        except asyncio.TimeoutError:
            evidence={'stop_reason':'time_limit'}
        except httpx.HTTPStatusError as failure:
            details = read_failure_details(failure,'store_context')
            evidence = {'stop_reason':details['code'],'read_failure':details}
        else:
            evidence=result.browser_evidence.get('price_retry')
            if evidence is None:
                evidence={'stop_reason':result.error_code or 'context_or_index_unverified'}
                if details := result.browser_evidence.get('read_failure'):
                    evidence['read_failure'] = details
        checkpoint = {'attempted_ids':[],'unresolved_ids':[],'next_offset':offset,**evidence}
        if not repair_evidence:
            checkpoint['retry_kind'] = 'saved_articles' if saved else 'network_index'
            if saved:
                checkpoint['next_offset'] = last_retry.get('new_index_position')
        observed = None
        if result is not None and checkpoint['attempted_ids']:
            attempted = candidates & set(checkpoint['attempted_ids'])
            checkpoint['attempted_ids'] = sorted(attempted)
            claimed = attempted - set(checkpoint['unresolved_ids'])
            # A network recheck may find the same article on a changed
            # package. That quote cannot fill the previous variant's price.
            previous_anchors = row.get('dixy_retry_anchors',{})
            different = {sku for offer in (*result.offers,*result.catalog_price_evidence)
                         if (sku := dixy_price_article(state,offer)) in claimed and sku in previous_anchors
                         and (canonical_text(offer.name) != canonical_text(previous_anchors[sku]['name'])
                              or previous_anchors[sku].get('product_id',offer.catalog_product_id or offer.id)
                              != (offer.catalog_product_id or offer.id))}
            if different:
                claimed -= different
                checkpoint['unresolved_ids'] = sorted(set(checkpoint['unresolved_ids']) | different)
                checkpoint.setdefault('unresolved_reasons',{}).update(dict.fromkeys(different,'variant_mismatch'))
            result = dixy_retry_result(state, result, claimed, started)
            observed = (request, result)
        if repair_evidence:
            summary = queue.finish_price_evidence_repair(row,checkpoint,candidates,observation=observed,started=started)
        else:
            summary = queue.finish_price_retry(row,checkpoint,observation=observed,started=started)
        if result and (scope := result.browser_evidence.get('failure_scope')):
            summary['failure_scope'] = scope
        if not repair_evidence and summary.get('confirmed') and result and result.offers:
            summary['search_id'] = engine._save_snapshot(request, [result])
        return summary


async def more_globus(engine, snapshot, search_id, request, state):
    from .globus_continuation import read_category_cursor

    queue = engine.catalog_queue
    active = queue.current(snapshot.request, state)
    if not active:
        return {'status':'cursor_expired','pages_read':0,'search_id':search_id}
    state = active['state']
    if state.get('globus_in_menu') is False:
        return {'status':'globus_category_not_in_menu','pages_read':0,'search_id':search_id}
    if cursor_position(state,following=True) is None:
        return {'status':'no_next_page','pages_read':0,'search_id':search_id}
    pause = max(active.get('retry_after',0), queue.source_retry_after('globus'))
    if pause > time.time():
        return {'status':'backoff','retry_after':pause,'pages_read':0,'search_id':search_id}
    try:
        result = await asyncio.wait_for(read_category_cursor(engine.transport,snapshot.request,state,
                                        max_pages=request.max_pages),request.budget_seconds)
    except asyncio.TimeoutError:
        return {'status':'time_limit','pages_read':0,'search_id':search_id}
    pages = result.browser_evidence.get('pagination') or []
    if not pages:
        reason = result.error_code or 'context_unverified'
        if reason in {'globus_category_boundary_changed','globus_category_overlap'} and state.get('next_offset'):
            updated = queue.restart_globus_category(snapshot.request,state)
            return {'status':'index_restarted','pages_read':0,'search_id':search_id,
                    'next_position':cursor_position(updated,following=True),'reason':reason}
        evidence = result.browser_evidence.get('read_failure') or {}
        if reason not in {'request_budget','time_limit','excluded_source'}:
            checkpoint = {**state,'read_failure':evidence}
            queue.record(snapshot.request,checkpoint,advance=True,pages_read=0,error=reason)
        return {'status':reason,'pages_read':0,'search_id':search_id,
                'retry_after':result.browser_evidence.get('retry_after'),
                'failure_scope':result.browser_evidence.get('failure_scope'),'read_failure':evidence}
    next_state, = pages
    if not same_cursor(state,next_state) or not same_branch(Store.model_validate(next_state['store']),
                                                           Store.model_validate(state['store'])):
        return {'status':'context_unverified','pages_read':0,'search_id':search_id}
    accepted = exact_branch_price_offers(next_state,result,set(processed_ids(next_state)))
    result = result.model_copy(update={'catalog_price_evidence':accepted})
    row = queue.record(snapshot.request,next_state,advance=True,pages_read=next_state['pages_read'],
                       observation=(snapshot.request,result))
    confirmed = row['state']
    original = next(row for row in snapshot.results if row.source == 'globus')
    earlier = original.browser_evidence.get('pagination',[])
    same_generation = any(item.get('globus_generation') == confirmed['globus_generation'] for item in earlier)
    prices = {reference_key(o):o for o in original.catalog_price_evidence if same_generation}
    prices.update((reference_key(o),o) for o in accepted)
    original.catalog_price_evidence = list(prices.values())
    original.stores = result.stores
    original.browser_evidence.update(branches=result.browser_evidence.get('branches',[]),
                                     pagination=[item for item in earlier if not same_cursor(item, confirmed)]+[confirmed])
    response = engine._comparison(snapshot.request,snapshot.results,search_id)
    response['continuation'] = {'pages_read':next_state['pages_read'],'cursor':confirmed,
        'stop_reason':result.error_code,'failure_scope':None,'yielded_after_page':False,
        'exact_prices_on_pages':len(accepted),'next_position':cursor_position(confirmed,following=True),
        'full_assortment_verified':False}
    return response


async def more(engine,search_id,request,*,expected_last_attempt=None,refresh_magnolia=False,refresh_lenta=False,
               magnolia_reader=None):
    async with engine.search_lock:
        snapshot=engine._get_snapshot(search_id)
        if request.source not in SUPPORTED_SOURCES:return {'status':'not_supported','source':request.source,
            'message':'Продолжение страниц этого источника не подтверждено. Поисковые подсказки не выдаются за полный каталог.'}
        states=[p for p in options(snapshot,refresh_magnolia=refresh_magnolia,refresh_lenta=refresh_lenta)
                if p['source']==request.source
                and (p.get('store') or {}).get('id')==request.store_id
                and (not request.query or p['query']==request.query)]
        if not states:return {'status':'no_next_page','message':'Нет подтверждённого продолжения этого каталога.'}
        if len(states)>1:raise ValueError('Выберите также запрос query: в подборке несколько категорий.')
        state=dict(states[0]);pages=[];reason=None
        saved = engine.catalog_queue.current(snapshot.request,state)
        if expected_last_attempt is not None:
            if not saved:
                return {'status':'cursor_expired'}
            if saved['last_attempt'] != expected_last_attempt:
                engine.catalog_queue.project_depth()
                return {'status':'cursor_already_advanced','next_position':cursor_position(saved['state'],following=True)}
        if request.source == 'globus':
            return await more_globus(engine,snapshot,search_id,request,state)
        if perekrestok_cursor_scope(state):
            from .perekrestok_progress import continue_category
            return await continue_category(engine,snapshot,search_id,request,state)
        listing_pages_read = 0
        dixy_addressed=request.source=='dixy' and cursor_channel(state) in DIXY_STORE_CHANNELS
        native_dixy=dixy_addressed and cursor_channel(state)=='dixy_web_store'
        lenta=request.source=='lenta'
        lenta_category=lenta_category_id(state)
        magnolia=request.source=='magnolia'
        magnolia_category=bool(magnolia_cursor_scope(state))
        if magnolia or dixy_addressed or lenta_category is not None:
            pause=engine.catalog_queue.source_retry_after(request.source)
            if pause>time.time():
                return {'status':'backoff','retry_after':pause,'pages_read':0,'search_id':search_id}
        kb=request.source=='krasnoe_beloe'
        bristol=request.source=='bristol'
        winelab=request.source=='winelab'
        amwine=request.source=='amwine'
        fixprice=request.source=='fixprice'
        packet_reader = winelab or amwine or fixprice
        local_budget_stops = {'request_budget','time_limit'}
        previous_day=observation_day(state.get('read_at',time.time()))
        if saved:
            if dixy_addressed and saved.get('last_error')=='catalog_total_changed':
                saved['state']=engine.catalog_queue.restart_offset_index(snapshot.request,saved['state'])
                saved.update(retry_after=0,seen_ids=[])
            if request.source=='pyaterochka' and cursor_position(saved['state'],following=True) is None:
                return {'status':'no_next_page','pages_read':0,'search_id':search_id}
            if saved.get('retry_after',0)>time.time():
                return {'status':'backoff','retry_after':saved['retry_after'],'pages_read':0,'search_id':search_id}
            state=saved['state']
            if cursor_position(state,following=True) is None and refresh_lenta:
                from .background_maintenance import read_status
                from .catalog_queue import lenta_refresh_due

                runtime = engine.transport.runtime
                due = lenta_refresh_due(saved)
                if due is None or due>time.time():
                    return {'status':'no_next_page','pages_read':0,'search_id':search_id}
                if (pause := catalog_cooldown(saved,read_status(runtime)))>time.time():
                    return {'status':'backoff','retry_after':pause,'pages_read':0,'search_id':search_id}
                refresh = lenta_refresh_context(runtime,state)
                if not refresh:
                    return {'status':'lenta_category_pass_required','pages_read':0,'search_id':search_id}
                state = engine.catalog_queue.restart_offset_index(snapshot.request,state | {'lenta_refresh':refresh})
                previous_day = observation_day(state['read_at'])
            elif cursor_position(state,following=True) is None:
                if not refresh_magnolia or (due := magnolia_refresh_due(saved)) is None or due>time.time():
                    return {'status':'no_next_page','pages_read':0,'search_id':search_id}
                from .background_maintenance import read_status
                from .deep_catalog import branch_matches

                runtime = engine.transport.runtime
                pause = catalog_cooldown(saved,read_status(runtime))
                if pause>time.time():
                    return {'status':'backoff','retry_after':pause,'pages_read':0,'search_id':search_id}
                store = Store.model_validate(state['store'])
                category = state['magnolia_category']
                accepted = CatalogProgress(runtime).saved_magnolia_category(store.id,state['query'],category['path'])
                if (not accepted or not accepted['complete']
                        or not branch_matches(accepted['store'],state['store'])
                        or any(accepted['published_category'][key]!=category[key]
                               for key in ('path','title','path_titles'))):
                    return {'status':'magnolia_category_pass_required','pages_read':0,'search_id':search_id}
                refresh = {'from_started_at':accepted['started_at'],'generation':uuid4().hex}
                state = engine.catalog_queue.restart_paged_index(snapshot.request,state | {'magnolia_refresh':refresh})
                previous_day = observation_day(state['read_at'])
            elif saved.get('read_day')==observation_day(time.time()):
                state['seen_ids']=saved['seen_ids']
        if request.source=='pyaterochka' and (pause:=engine.catalog_queue.source_retry_after('pyaterochka'))>time.time():
            return {'status':'backoff','retry_after':pause,'pages_read':0,'search_id':search_id,
                    'failure_scope':'source'}
        if kb and state.get('kb_manifest_day') != observation_day(time.time()):
            return {'status':'manifest_expired','pages_read':0,'search_id':search_id,
                    'message':'Сохранённая выдача относится к другому дню. Новый поиск получит список кандидатов на сегодня.'}
        if amwine and state.get('am_manifest_day') not in (None,observation_day(time.time())):
            state=engine.catalog_queue.restart_offset_index(snapshot.request,state)
        following_position = cursor_position(state,following=True)
        cursor_day = observation_day(state.get('read_at',time.time()))
        restart_index = cursor_day != observation_day(time.time())
        if dixy_addressed and following_position and not restart_index:
            from .deep_catalog import branch_matches

            store = state['store']
            window = CatalogProgress(engine.transport.runtime).saved_pass(
                'dixy',store['id'],cursor_channel(state),state['query'])
            if (window and window.get('day')==cursor_day and window.get('scope')==state.get('scope')
                    and window.get('starts_at_zero') is False and window.get('next_offset')==following_position
                    and branch_matches(window.get('store'),store)):
                # Legacy workers can save a current-day tail from a previous day's index.
                restart_index = True
        if ((dixy_addressed or lenta or magnolia or bristol or winelab or fixprice) and following_position
                and not (magnolia_category and following_position == [0,0])
                and restart_index):
            state=(engine.catalog_queue.restart_paged_index if magnolia else
                   engine.catalog_queue.restart_offset_index)(snapshot.request,state)
        state = {key:value for key,value in state.items() if key != 'read_failure'}
        deadline=asyncio.get_running_loop().time()+request.budget_seconds
        restarted = False
        failure_scope = None
        failure_evidence = {}
        yielded = False
        async def read_pages(active_worker=None):
            nonlocal state, reason, restarted, failure_scope, yielded, listing_pages_read
            nonlocal failure_evidence
            for _ in range(1 if packet_reader else request.max_pages):
                req=snapshot.request.model_copy(update={'sources':[request.source],'query':state['query'],
                    'match_queries':[],'refresh':True,'pyaterochka_store':None,'catalog_offset':0})
                if request.source=='pyaterochka':
                    expected=Store.model_validate(state['store'])
                    req=req.model_copy(update={'pyaterochka_store':expected.id,'catalog_offset':state['next_offset'],'per_source_limit':state['limit']})
                    reader=BackgroundX5(engine.transport)
                    reader.continuation_state=state
                    reader.verify_boundary=True
                elif request.source=='dixy':
                    expected=Store.model_validate(state['store'])
                    reader=active_worker or (DixyNative(engine.transport,target_ids=[expected.id])
                            if cursor_channel(state)=='dixy_web_store' else Dixy(engine.transport))
                    reader.continuation_state=state
                elif request.source=='perekrestok':
                    expected=Store.model_validate(state['store'])
                    reader=active_worker or PerekrestokContinuation(engine.transport)
                    reader.continuation_state=state
                elif lenta:
                    expected=Store.model_validate(state['store'])
                    reader=Lenta(engine.transport)
                    reader.continuation_state=state
                elif magnolia or bristol:
                    expected=Store.model_validate(state['store'])
                    reader=active_worker
                    reader.continuation_state=state
                elif winelab:
                    expected=Store.model_validate(state['store'])
                    reader=WinelabNative()
                elif amwine:
                    expected=Store.model_validate(state['store'])
                    reader=Amwine(engine.transport)
                elif fixprice:
                    expected=Store.model_validate(state['store'])
                    reader=FixPriceNative()
                elif kb:
                    reader, native_client = active_worker
                else:
                    reader=active_worker or BackgroundOzon(engine.transport)
                    reader.continuation_state=state
                if request.source in {'perekrestok','ozon_fresh'} or dixy_addressed or lenta or magnolia or bristol:
                    reader.verify_boundary = not pages
                remaining=deadline-asyncio.get_running_loop().time()
                if remaining<=0:reason='time_limit';break
                operation = (reader.continue_catalog(req,state,request.max_pages) if packet_reader else
                             reader.continue_catalog(native_client,req,state) if kb else
                             reader.read_catalog(req) if active_worker else reader.search(req))
                try:result=await asyncio.wait_for(operation,remaining)
                except asyncio.TimeoutError:
                    # Preserve the last saved position; release the worker before next tick.
                    reason='time_limit'
                    break
                except BudgetExceeded:
                    if not (bristol or packet_reader):
                        raise
                    reason='request_budget'
                    break
                if lenta_category is not None and (details := result.browser_evidence.get('read_failure')):
                    from .catalog_queue import CURSOR_FAILURE_COOLDOWN
                    failure_scope='source'
                    pause=max(time.time()+CURSOR_FAILURE_COOLDOWN,details.get('retry_after',0))
                    engine.catalog_queue.pause_source('lenta',pause)
                    state={**state,'read_failure':details}
                if dixy_addressed:
                    details = result.browser_evidence.get('read_failure') or next(
                        (part.get('read_failure') for part in result.browser_evidence.get('pagination',())
                         if part.get('read_failure')), None)
                    if publisher_retry := dixy_publisher_retry_after({'read_failure':details}):
                        engine.catalog_queue.pause_source('dixy',publisher_retry)
                restart_branch = (request.source == 'perekrestok'
                        and result.browser_evidence.get('pagination_restart_sap_id') == state.get('sap_id')
                        and result.browser_evidence.get('pagination_restart_sap_id')
                        and len(result.stores) == 1 and same_branch(result.stores[0], expected))
                address = normalized_address(state.get('selected_address'))
                restart_address = (request.source == 'ozon_fresh' and address and
                    normalized_address(result.browser_evidence.get('pagination_restart_address')) == address)
                restart_offset = ((request.source=='pyaterochka' or dixy_addressed or lenta or bristol or winelab or amwine or fixprice) and len(result.stores) == 1
                    and (same_winelab_branch(result.stores[0], expected,state.get('winelab_locator_only',False))
                         if winelab else same_branch(result.stores[0], expected))
                    and result.browser_evidence.get('pagination_restart_store_id') == expected.id)
                restart_magnolia = (magnolia and len(result.stores) == 1 and same_branch(result.stores[0], expected)
                    and result.browser_evidence.get('pagination_restart_store_id') == expected.id)
                if (result.source == request.source and result.error_code == 'page_changed'
                        and not restarted and (restart_branch or restart_address or restart_offset or restart_magnolia)):
                    if winelab and (details := result.browser_evidence.get('read_failure')):
                        state = state | {'read_failure':details}
                    if request.source=='pyaterochka':
                        # The generic offset reset predates X5's processed-ID
                        # checkpoint. Do not retain the old window as new work.
                        state={key:value for key,value in state.items()
                               if key not in {'processed_product_ids','previous_window_verified','read_failure'}}
                    state = (engine.catalog_queue.restart_offset_index(snapshot.request, state,
                                 result.browser_evidence.get('pagination_restart_total')) if restart_offset
                             else engine.catalog_queue.restart_paged_index(snapshot.request, state))
                    pages.clear()
                    reason = 'index_restarted'
                    restarted = True
                    if request.source=='pyaterochka' or lenta_category is not None:
                        # A changed generation starts in a later bounded job;
                        # this one must not read or replace any further prices.
                        break
                    continue
                if (bristol or packet_reader) and (result.source != request.source or result.cache_hit
                        or result.status not in {'ok','partial'} or result.read_method == 'access_check'):
                    reason=result.error_code or result.status
                    failure_scope=result.browser_evidence.get('failure_scope')
                    if bristol and result.source=='bristol' and not result.cache_hit:
                        if details := result.browser_evidence.get('read_failure'):
                            state = state | {'read_failure':details}
                    break
                next_state=next((p for p in result.browser_evidence.get('pagination',[]) if same_cursor(p,state)),None)
                if next_state is None:
                    reason=result.error_code or (result.status if result.status in {'network_blocked','needs_login','disabled'} else 'context_unverified')
                    failure_scope=result.browser_evidence.get('failure_scope')
                    if request.source == result.source == 'perekrestok':
                        failure_evidence = catalog_failure_evidence(result.browser_evidence)
                    if details := result.browser_evidence.get('read_failure'):
                        state = state | {'read_failure':details}
                    break
                terminal_label_stop = (fixprice and next_state.get('next_offset') is None
                                       and result.error_code and result.error_code==next_state.get('fp_label_error'))
                if (bristol or packet_reader) and result.error_code and not terminal_label_stop:
                    next_state={**next_state,'stop_reason':next_state.get('stop_reason') or result.error_code}
                if request.source in {'pyaterochka','dixy','perekrestok','lenta','magnolia','bristol','amwine','fixprice'}:
                    actual=Store.model_validate(next_state['store'])
                    valid=same_branch(actual, expected)
                    if bristol:
                        valid = valid and state.get('shop_id') is not None and all(
                            key in state and key in next_state and next_state[key] == state[key]
                            for key in ('shop_id','community_id'))
                elif winelab:
                    actual=Store.model_validate(next_state['store'])
                    valid=(next_state.get('winelab_locator_only') is False and
                           same_winelab_branch(actual,expected,state.get('winelab_locator_only',False)))
                else:
                    valid=normalized_address(next_state.get('selected_address'))==normalized_address(state.get('selected_address'))
                if not valid:reason='context_unverified';break
                position=cursor_position(state,following=True)
                following=cursor_position(next_state,following=True)
                if fixprice:
                    try:
                        fixprice_progress(next_state,state)
                        if next_state['pages_read'] > request.max_pages:
                            raise ValueError('fixprice_budget_unverified')
                    except (KeyError,TypeError,ValueError):
                        reason='pagination_unverified'
                        break
                    stop=next_state.get('stop_reason') or result.error_code
                    if (next_state['pages_read']==0 and not processed_ids(next_state)
                            and cursor_position(next_state)==position and following==position
                            and stop in local_budget_stops):
                        state={**next_state,'read_at':next_state.get('read_at',time.time())}
                        engine.catalog_queue.record(snapshot.request,state,advance=True,pages_read=0)
                        reason=stop
                        break
                if amwine:
                    cards = next_state.get('pages_read')
                    if type(cards) is not int or not 0 <= cards <= 6 * request.max_pages:
                        reason='pagination_unverified'
                        break
                    listing = None
                    if next_state.get('am_category') and next_state.get('am_listing_batch') is not None:
                        try:
                            listing = am_listing_progress(next_state,state)
                            if listing['pages_read'] > request.max_pages:
                                raise ValueError('am_listing_budget_unverified')
                        except ValueError:
                            reason='listing_context_unverified'
                            break
                    stop = next_state.get('stop_reason') or result.error_code
                    if (listing is not None and cards == 0 and not processed_ids(next_state)
                            and cursor_position(next_state) == position and following == position):
                        if next_state.get('am_manifest_day') != observation_day(time.time()):
                            state=engine.catalog_queue.restart_offset_index(snapshot.request,state)
                            reason='index_restarted'
                            break
                        next_state.update(seen_ids=state.get('seen_ids',[]),
                                          read_at=next_state.get('read_at',time.time()))
                        state=next_state
                        pages.append(result)
                        reason=stop
                        engine.catalog_queue.record(snapshot.request,state,advance=True,pages_read=0,
                            error=None if stop in local_budget_stops else stop,
                            offers=result.offers,observation=(req,result))
                        listing_pages_read = listing['pages_read']
                        failure_scope = result.browser_evidence.get('failure_scope')
                        break
                    if (cards == 0 and not processed_ids(next_state) and cursor_position(next_state) == position
                            and following == position and stop in local_budget_stops):
                        state = {**next_state,'read_at':next_state.get('read_at',time.time())}
                        engine.catalog_queue.record(snapshot.request,state,advance=True,pages_read=0)
                        reason=stop
                        break
                if cursor_position(next_state)!=position or (following is not None and following<=position):
                    reason=next_state.get('stop_reason') or (result.error_code if kb or bristol or packet_reader else None) or 'pagination_ignored'
                    if cursor_position(next_state)==position and (details := next_state.get('read_failure')):
                        state = state | {'read_failure':details}
                        failure_scope = 'branch'
                    break
                stamp=time.time()
                same_day=observation_day(state.get('read_at',stamp))==observation_day(stamp)
                if kb and state['kb_manifest_day'] != observation_day(stamp):
                    reason='manifest_expired'
                    break
                if magnolia and not same_day and position != [0,0]:
                    state=engine.catalog_queue.restart_paged_index(snapshot.request,state)
                    pages.clear()
                    reason='index_restarted'
                    break
                if amwine and next_state.get('am_manifest_day') != observation_day(stamp):
                    state=engine.catalog_queue.restart_offset_index(snapshot.request,state)
                    pages.clear()
                    reason='index_restarted'
                    break
                if (bristol or winelab or fixprice) and not same_day and position != 0:
                    state=engine.catalog_queue.restart_offset_index(snapshot.request,state)
                    pages.clear()
                    reason='index_restarted'
                    break
                previous_total=state.get('total_index_hits')
                next_total=next_state.get('total_index_hits')
                first_magnolia_page = magnolia_category and position == [0,0]
                may_discover_total = previous_total is None and (dixy_addressed or lenta or bristol or packet_reader
                                                                or first_magnolia_page)
                if same_day and previous_total!=next_total and not may_discover_total:
                    if (dixy_addressed or bristol or winelab or fixprice) and isinstance(next_total,int):
                        state=engine.catalog_queue.restart_offset_index(snapshot.request,state,next_total)
                        reason='index_restarted'
                        break
                    reason='catalog_total_changed'
                    break
                observed=processed_ids(next_state)
                seen=set(state.get('seen_ids',processed_ids(state))) if same_day else set()
                read_rows = next_state['pages_read'] if amwine else len(observed)
                if amwine and (len(observed)>read_rows or (following is None and type(next_total) is int
                                                         and position+read_rows!=next_total)):
                    reason='pagination_gap'
                    break
                if isinstance(position,int) and following is not None and following!=position+read_rows:
                    reason='pagination_gap'
                    break
                if seen.intersection(observed) or len(set(observed))!=len(observed):
                    if (dixy_addressed or bristol or winelab or fixprice) and not restarted and len(set(observed))==len(observed):
                        state=engine.catalog_queue.restart_offset_index(snapshot.request,state,next_total)
                        reason='index_restarted'
                        break
                    reason='overlapping_pages'
                    break
                if not same_day:
                    pages.clear()
                if fixprice or bristol_cursor_scope(next_state) or magnolia_cursor_scope(next_state):
                    accepted=exact_branch_price_offers(next_state,result,set(observed))
                    accepted_ids={id(offer) for offer in accepted}
                    result=result.model_copy(update={
                        'offers':[offer for offer in result.offers if id(offer) in accepted_ids],
                        'catalog_price_evidence':[offer for offer in result.catalog_price_evidence if id(offer) in accepted_ids]})
                if request.source=='pyaterochka' and result.error_code:
                    details=next_state.get('read_failure') or result.browser_evidence.get('read_failure')
                    if (isinstance(details,dict) and details.get('stage')=='detail'
                            and details.get('code')==result.error_code):
                        next_state={**next_state,'stop_reason':result.error_code,'read_failure':details}
                next_state.update(seen_ids=sorted(seen|set(observed)),
                                  read_at=next_state.get('read_at',stamp) if packet_reader else stamp)
                if magnolia_category and (refresh := state.get('magnolia_refresh')):
                    next_state['magnolia_refresh'] = refresh
                state=next_state;pages.append(result)
                reason=state.get('stop_reason') or (result.error_code if kb or bristol or packet_reader else None)
                saved_page = engine.catalog_queue.record(snapshot.request,state,advance=True,
                                                         pages_read=state.get('pages_read',0) if packet_reader else len(observed) if kb else 1,
                                                         error=None if terminal_label_stop or (kb or bristol or packet_reader) and reason in local_budget_stops else reason,
                                                         offers=result.offers,observation=(req,result))
                if amwine and listing is not None:
                    listing_pages_read = listing['pages_read']
                failure_scope = ('source' if request.source=='pyaterochka'
                    and result.browser_evidence.get('failure_scope')=='source'
                    else 'branch' if state.get('read_failure') else result.browser_evidence.get('failure_scope'))
                if reason == 'request_budget' and saved_page and not saved_page['last_error']:
                    failure_scope = None
                if reason or following is None:break
                if request.yield_at_page_boundary:
                    # Admit tasks queued by the event loop before starting another network read.
                    await asyncio.sleep(0)
                    if getattr(engine.search_lock,'has_waiters',False):
                        yielded = True
                        break

        worker=None
        if bristol:
            worker=Bristol(engine.transport)
        if request.max_pages>1:
            if native_dixy:
                worker=DixyNative(engine.transport,target_ids=[state['store']['id']])
            elif request.source=='perekrestok':
                worker=PerekrestokContinuation(engine.transport)
            elif request.source=='ozon_fresh':
                worker=BackgroundOzon(engine.transport)
        if magnolia:
            if magnolia_reader is not None:
                await read_pages(magnolia_reader)
            else:
                async with Magnolia(engine.transport).client() as client:
                    await read_pages(Magnolia(engine.transport, continuation_client=client))
        elif kb:
            reader=KBMobile(engine.transport)
            try:
                async with reader.client() as client:
                    await read_pages((reader,client))
            except BudgetExceeded:
                reason='request_budget'
            except KBError as error:
                reason=error.code
                if error.retry_after:
                    state={**state,'kb_retry_after':error.retry_after}
            except (httpx.HTTPError,OSError,TypeError,ValueError):
                reason='mobile_catalog_unverified'
        elif worker:
            ready_limit=55 if native_dixy else 45
            try:
                failure=await worker.with_worker(lambda: read_pages(worker),ready_timeout=min(ready_limit,request.budget_seconds))
            except BudgetExceeded:
                if not bristol:
                    raise
                failure=None
                reason='request_budget'
            if isinstance(failure,SourceResult):
                reason=failure.error_code or failure.status
                failure_scope=failure.browser_evidence.get('failure_scope')
                if request.source == failure.source == 'perekrestok':
                    failure_evidence = catalog_failure_evidence(failure.browser_evidence)
                if bristol and (details := failure.browser_evidence.get('read_failure')):
                    state = state | {'read_failure':details}
        else:
            await read_pages()
        if reason=='index_restarted':
            return {'status':'index_restarted','pages_read':0,'search_id':search_id,
                    **({'listing_pages_read':0} if amwine and state.get('am_category') else {}),
                    'next_position':cursor_position(state, following=True),
                    **({'read_failure':state['read_failure']} if 'read_failure' in state else {}),
                    'message':'Выдача изменилась. Следующий проход начнётся с первой страницы.'}
        finished_label_stop = (fixprice and pages and cursor_position(state,following=True) is None
                               and reason==state.get('fp_label_error'))
        if (reason and (not pages or reason!=state.get('stop_reason')) and not finished_label_stop
                and not ((kb or bristol or packet_reader or magnolia_category or lenta_category is not None)
                         and reason in local_budget_stops)):
            engine.catalog_queue.record(snapshot.request,state,advance=True,pages_read=0,error=reason)
        if not pages:
            x5_pause = (engine.catalog_queue.source_retry_after('pyaterochka')
                        if request.source=='pyaterochka' and failure_scope=='source' else 0)
            return {'status':reason or 'unavailable','pages_read':0,'search_id':search_id,'failure_scope':failure_scope,
                    **failure_evidence,
                    **({'retry_after':x5_pause} if x5_pause else {}),
                    **({'listing_pages_read':listing_pages_read} if amwine and state.get('am_category') else {}),
                    **({'read_failure':state['read_failure']} if 'read_failure' in state else {})}
        if magnolia_reader is not None:
            return {'status':reason or 'category_page_read','pages_read':len(pages),
                    'next_position':cursor_position(state,following=True),
                    'failure_scope':failure_scope,'yielded_after_page':yielded,
                    **({'read_failure':state['read_failure']} if 'read_failure' in state else {})}
        original=next(r for r in snapshot.results if r.source==request.source)
        if kb:
            latest = pages[-1]
            original.stores = latest.stores
            original.browser_evidence.update(latest.browser_evidence)
        elif packet_reader:
            latest = pages[-1]
            stores = {store.id:store for store in (*original.stores,*latest.stores)}
            branches = {row['store_id']:row for row in
                        (*original.browser_evidence.get('branches',[]),*latest.browser_evidence.get('branches',[]))}
            original.stores = list(stores.values())
            if fixprice:
                checked=set(original.browser_evidence.get('checked_store_ids',[]))
                checked.update(latest.browser_evidence.get('checked_store_ids',[]))
                checked.add(state['store']['id'])
                original.browser_evidence['checked_store_ids']=sorted(checked)
                verified=len(checked)
            else:
                verified = sum(bool(branch.get('verified_product_cards')) for branch in branches.values()) if amwine else len(stores)
            original.browser_evidence.update(branches=list(branches.values()),verified_branch_count=verified)
        same_pass = not restarted and observation_day(state['read_at'])==previous_day
        keep_other_channels = request.source == 'perekrestok'
        keep_other_stores = packet_reader or keep_other_channels
        channel = cursor_channel(state)
        merged={reference_key(o):o for o in original.offers
                if same_pass or keep_other_channels and o.sales_channel!=channel
                or keep_other_stores and o.store and o.store.id!=request.store_id}
        for result in pages:
            if request.source == 'perekrestok':
                result = engine._apply_product_labels(result)
            for o in result.offers:merged[reference_key(o)]=o
        if fixprice:
            evidence={reference_key(o):o for o in original.catalog_price_evidence
                      if same_pass or o.store and o.store.id!=request.store_id}
            for result in pages:
                for o in result.catalog_price_evidence:evidence[reference_key(o)]=o
            original.catalog_price_evidence=list(evidence.values())
        original.offers=list(merged.values())
        original.browser_evidence['pagination']=[p for p in original.browser_evidence.get('pagination',[]) if not same_cursor(p,state)]+[state]
        response=engine._comparison(snapshot.request,snapshot.results,search_id)
        response['continuation']={'pages_read':state['pages_read'] if packet_reader else len(pages),
            'stop_reason':reason,'cursor':state,'failure_scope':failure_scope,
            **failure_evidence,
            'yielded_after_page':yielded,
            'note':'Добавлены выбранные страницы/карточки. У прежних цен остаётся своё время; для непрочитанных карточек страница повторяется с проверкой порядка SKU.'}
        if request.source=='pyaterochka':
            response['continuation']['note'] = (
                'Добавлены проверенные окна адресной выдачи. Каждая цена хранит время своего наблюдения. '
                'Отдельные поля непрочитанных карточек остаются неизвестными.'
            )
        if request.source=='pyaterochka' and failure_scope=='source' and reason:
            response['retry_after']=engine.catalog_queue.source_retry_after('pyaterochka')
        if amwine and state.get('am_category'):
            response['continuation']['listing_pages_read'] = listing_pages_read
        return response
