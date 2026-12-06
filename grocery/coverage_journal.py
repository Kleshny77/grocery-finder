"""Public catalog evidence retained locally; no cookies or raw account responses."""
import json
import os
import fcntl
from pathlib import Path

from .preferences import sales_scope_allowed
from .discounts import price_is_current
from .normalize import distance
from .ranking import normalized_address
from .coverage_scope import price_scope


READ_STATES = {'offers', 'no_matches', 'read_no_discounts', 'empty_catalog'}
PROMOTION_READ_STATES = READ_STATES | {'prices_hidden', 'prices_unpublished'}
PROMOTION_SCOPES = {'published_promotions', 'published_district_promotions', 'promotions'}


def read_attempt(source, state, stamp, query, *, channel=None, method=None, declared_scope=None,
                 scan=None, price_failures=None):
    if not declared_scope and state == 'read_no_discounts':
        declared_scope = 'published_promotions'
    if not declared_scope and isinstance(scan, dict) and scan.get('kind') in PROMOTION_SCOPES:
        declared_scope = scan['kind']
    attempt = {'state': state, 'observed_at': stamp, 'query': query,
               'price_scope': price_scope(source, channel, method, declared_scope)}
    if channel:
        attempt['sales_channel'] = channel
    if method:
        attempt['read_method'] = method
    if declared_scope:
        attempt['scope'] = declared_scope
    if price_failures:
        attempt['price_failures'] = price_failures
    return attempt


def interpret_legacy_reads(entry, source):
    """Reclassify older evidence without inventing a new observation time."""
    for field in ('last_attempt', 'last_catalog_read', 'last_promotion_read'):
        attempt = entry.get(field)
        if not isinstance(attempt, dict):
            continue
        channel, method = attempt.get('sales_channel'), attempt.get('read_method')
        declared = attempt.get('scope')
        # Borrow context only from the same observation, never from a later price.
        for related in (entry.get('last_attempt'), entry.get('last_price_example')):
            if isinstance(related, dict) and related.get('observed_at') == attempt.get('observed_at'):
                channel = channel or related.get('sales_channel')
                method = method or related.get('read_method')
                declared = declared or related.get('scope')
        scan = entry.get('last_promotion_scan') or {}
        if scan.get('observed_at') != attempt.get('observed_at'):
            scan = None
        interpreted = read_attempt(source, attempt.get('state'), attempt.get('observed_at'), attempt.get('query'),
            channel=channel, method=method, declared_scope=declared, scan=scan)
        entry[field] = attempt | interpreted
    previous = entry.get('last_catalog_read') or {}
    if previous.get('price_scope') == 'promotions':
        if previous.get('observed_at', '') >= (entry.get('last_promotion_read') or {}).get('observed_at', ''):
            entry['last_promotion_read'] = previous
        entry.pop('last_catalog_read', None)


def branch_reads(result):
    """Retain each native channel's branch/time, including empty promotion feeds."""
    evidence = result.browser_evidence
    reads = []

    def append(branch, context, fallback_channels=()):
        if not isinstance(branch, dict) or branch.get('store_id') is None:
            return
        channel = branch.get('sales_channel') or context.get('catalog_channel') or context.get('sales_channel')
        if not channel and len(fallback_channels) == 1:
            channel = fallback_channels[0]
        if not sales_scope_allowed(result.source, channel):
            return
        reads.append({**branch, 'store_id': str(branch['store_id']), 'sales_channel': channel,
            'read_method': context.get('read_method', result.read_method),
            'status': context.get('status', result.status),
            'scope': branch.get('scope') or context.get('scope'),
            'observed_at': branch.get('observed_at') or context.get('observed_at') or result.observed_at})

    for channel in evidence.get('channel_results', []):
        if not isinstance(channel, dict):
            continue
        channels = channel.get('sales_channels') or []
        for branch in channel.get('branches', []):
            append(branch, channel, channels)
    for branch in evidence.get('branches', []):
        if not isinstance(branch, dict):
            continue
        # MultiCatalog's top-level branch map collapses channels; use native rows.
        matching = [read for read in reads if read['store_id'] == str(branch.get('store_id'))
                    and (not branch.get('sales_channel') or read['sales_channel'] == branch['sales_channel'])]
        if not matching:
            context = {**evidence, 'scope': None} if evidence.get('channel_results') else evidence
            append(branch, context)
    if not reads and not result.offers and result.status in {'ok', 'partial'} and result.read_method != 'access_check':
        channel = evidence.get('catalog_channel') or evidence.get('sales_channel')
        if price_scope(result.source, channel, result.read_method, evidence.get('scope')) == 'promotions':
            for store in result.stores:
                append({'store_id': store.id, 'state': 'no_matches'}, evidence)
    return reads


def offer_read_context(result, offer, reads):
    matching = [read for read in reads if read['store_id'] == offer.store.id
                and read['sales_channel'] == offer.sales_channel]
    context = dict(max(matching, key=lambda read: read['observed_at'])) if matching else {}
    declared = (offer.metrics.get('catalog_read') or {}).get('scope')
    if not declared:
        declared = context.get('scope')
    if not declared and not result.browser_evidence.get('channel_results'):
        declared = result.browser_evidence.get('scope')
    return {**context, 'scope': declared, 'read_method': context.get('read_method', result.read_method)}


def load_journal(path):
    try:
        data=json.loads(Path(path).read_text())
        if data.get('version') in {1,2} and isinstance(data.get('branches'),dict) and isinstance(data.get('networks'),dict):
            if data['version'] == 1:
                # Legacy examples did not distinguish payable and reference prices.
                for entry in data['branches'].values():
                    entry.pop('last_price_example', None)
                    if entry.get('last_attempt', {}).get('state') == 'offers':
                        entry['last_attempt']['state'] = 'not_checked'
                data['version'] = 2
            for key, entry in data['branches'].items():
                if isinstance(entry, dict):
                    interpret_legacy_reads(entry, entry.get('source') or key.partition(':')[0])
            return data
    except (OSError,ValueError,AttributeError):
        pass
    return {'version':2,'branches':{},'networks':{}}


def price_example(offer, method=None, declared_scope=None):
    sample = {key:getattr(offer,key) for key in ('id','name','price_rub','price_basis',
        'sales_channel','observed_at','url','price_is_reference_only','price_context_method',
        'price_valid_until','price_audience')}
    sample['price_scope'] = price_scope(offer.source, offer.sales_channel, offer.price_context_method or method, declared_scope)
    if method:
        sample['read_method'] = method
    if declared_scope:
        sample['scope'] = declared_scope
    return sample


class CoverageJournal:
    def __init__(self,runtime):
        self.path=Path(runtime)/'coverage-observations.json'

    @property
    def data(self):
        return load_journal(self.path)

    def record(self,request,result):
        if result.cache_hit or not sales_scope_allowed(result.source, result.browser_evidence.get('catalog_channel')):
            return
        fd = os.open(self.path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._record(request, result, self.data)

    def _record(self,request,result,data):
        from .magnit_coverage_recovery import recover_legacy_magnit_promotions

        recover_legacy_magnit_promotions(data,self.path.parent/'promotion-jobs.sqlite3')
        source=result.source
        reads = branch_reads(result)
        if result.observed_at >= data['networks'].get(source, {}).get('observed_at', ''):
            data['networks'][source]={
                'status':result.status,'observed_at':result.observed_at,'query':request.query,
                'address':request.location.address,'radius_m':request.location.radius_m,
                'read_method':result.read_method,'truncated':result.truncated,'error_code':result.error_code}
            if channel := result.browser_evidence.get('catalog_channel'):
                data['networks'][source]['sales_channel'] = channel
            data['networks'][source]['price_scope'] = price_scope(source,
                result.browser_evidence.get('catalog_channel') or result.browser_evidence.get('sales_channel'),
                result.read_method, result.browser_evidence.get('scope'))
            if declared := result.browser_evidence.get('scope'):
                data['networks'][source]['scope'] = declared
        # Only a priced, store-scoped offer supplies price evidence. A store
        # directory, access probe or generic brand catalog cannot supply it.
        priced={}
        channel_prices={}
        scope_prices={}
        if result.status in {'ok','partial'} and result.read_method in {'api','native_browser','pomerado'}:
            for offer in result.offers:
                store=offer.store
                if (offer.price_is_reference_only or offer.price_audience == 'personal' or offer.cache_hit
                    or not price_is_current(offer.price_valid_until) or offer.source!=source or not sales_scope_allowed(source, offer.sales_channel) or
                    not offer.store_context_verified or offer.fulfillment!='pickup' or not store or
                    not store.id or not store.address or store.latitude is None or store.longitude is None):continue
                if store.id not in priced or offer.observed_at>priced[store.id].observed_at:priced[store.id]=offer
                channels = channel_prices.setdefault(store.id,{})
                if offer.sales_channel not in channels or offer.observed_at > channels[offer.sales_channel].observed_at:
                    channels[offer.sales_channel] = offer
                context = offer_read_context(result, offer, reads)
                scope = price_scope(source, offer.sales_channel, offer.price_context_method or context['read_method'], context['scope'])
                scopes = scope_prices.setdefault(store.id, {})
                if scope not in scopes or offer.observed_at > scopes[scope].observed_at:
                    scopes[scope] = offer
        stores={s.id:s for s in result.stores if s.id and s.address and s.latitude is not None and s.longitude is not None}
        stores.update({key:offer.store for key,offer in priced.items()})
        # A priced offer supplies a branch/channel even if its native reader
        # did not publish an explicit branch row. Do not use the aggregate clock.
        native_reads = reads.copy()
        for store_id, scopes in scope_prices.items():
            for offer in scopes.values():
                channel = offer.sales_channel
                context = offer_read_context(result, offer, native_reads)
                reads.append({**context, 'store_id': store_id, 'state': 'offers', 'sales_channel': channel,
                    'status': 'ok', 'read_method': context.get('read_method', result.read_method),
                    'scope': context['scope'],
                    'observed_at': context.get('observed_at') or offer.observed_at})
        for store_id in {read['store_id'] for read in reads}:
            observed = [read for read in reads if read['store_id'] == store_id]
            attempts = [(read, read_attempt(source,
                'prices_hidden' if read.get('state') == 'offers' and
                    read.get('sales_channel') not in channel_prices.get(store_id, {}) else read.get('state'),
                read['observed_at'], request.query, channel=read.get('sales_channel'), method=read['read_method'],
                declared_scope=read.get('scope'), scan=read.get('scan'),
                price_failures=read.get('price_failures'))) for read in observed]
            attempts = [(read, attempt) for read, attempt in attempts if attempt['state'] in {
                'offers','no_matches','read_no_discounts','unavailable','unmapped','not_checked','prices_hidden',
                'empty_catalog','context_mismatch','directory_not_listed','prices_unpublished','prices_unverified'}]
            if not attempts:
                continue
            _, attempt = max(attempts, key=lambda pair: (pair[1]['observed_at'], pair[1]['state'] == 'offers'))
            state = attempt['state']
            key=source+':'+store_id;prior=data['branches'].get(key,{})
            store=stores.get(store_id)
            if store is None and not prior:continue
            previous = prior.get('store') or {}
            moved = (store and normalized_address(store.address)!=normalized_address(previous.get('address'))
                     and previous.get('latitude') is not None and previous.get('longitude') is not None
                     and distance(store.latitude,store.longitude,previous['latitude'],previous['longitude'])>30)
            if moved:
                # Do not let a delayed replay transfer the former address's
                # prices to a newer location, or treat a failed read as a move.
                if (state not in {'offers','no_matches','read_no_discounts','empty_catalog'}
                        or attempt['observed_at'] <= (prior.get('last_attempt') or {}).get('observed_at','')):
                    continue
                prior = {'location_changed_at':attempt['observed_at'],'previous_address':previous['address']}
            entry={**prior,'source':source,'store_id':store_id}
            if attempt['observed_at'] >= (prior.get('last_attempt') or {}).get('observed_at', ''):
                entry['last_attempt']=attempt
                if store:entry['store']=store.model_dump()
            for read, reading in attempts:
                scan = read.get('scan')
                if isinstance(scan, dict) and scan.get('pages_read', 0) > 0:
                    if reading['observed_at'] >= (entry.get('last_promotion_scan') or {}).get('observed_at', ''):
                        entry['last_promotion_scan'] = scan | {'observed_at': reading['observed_at']}
                if read['status'] not in {'ok','partial'} or read['read_method'] == 'access_check':
                    continue
                field = ('last_promotion_read' if reading['price_scope'] == 'promotions' else
                         'last_catalog_read' if reading['price_scope'] in {'branch_catalog','online_pickup'} else None)
                read_states = PROMOTION_READ_STATES if field == 'last_promotion_read' else READ_STATES
                if field and reading['state'] in read_states and reading['observed_at'] >= (entry.get(field) or {}).get('observed_at', ''):
                    entry[field] = reading
            if store_id in priced and priced[store_id].observed_at >= (prior.get('last_price_example') or {}).get('observed_at', ''):
                offer = priced[store_id]
                context = offer_read_context(result, offer, native_reads)
                entry['last_price_example']=price_example(offer, context.get('read_method'), context.get('scope'))
            if store_id in channel_prices:
                history = dict(prior.get('last_prices_by_channel') or {})
                if previous_price := prior.get('last_price_example'):
                    if previous_price.get('sales_channel'):
                        channel = previous_price['sales_channel']
                        equivalent = history.get(channel) or {}
                        if (previous_price.get('observed_at') or '') >= (equivalent.get('observed_at') or ''):
                            history[channel] = previous_price
                for channel, offer in channel_prices[store_id].items():
                    if offer.observed_at >= (history.get(channel,{}).get('observed_at') or ''):
                        context = offer_read_context(result, offer, native_reads)
                        history[channel] = price_example(offer, context.get('read_method'), context.get('scope'))
                entry['last_prices_by_channel'] = history
            if store_id in scope_prices:
                history = dict(prior.get('last_prices_by_scope') or {})
                previous_price = prior.get('last_price_example')
                if previous_price:
                    scope = previous_price.get('price_scope') or price_scope(source,
                        previous_price.get('sales_channel'), previous_price.get('price_context_method') or
                        previous_price.get('read_method'), previous_price.get('scope'))
                    if previous_price.get('observed_at', '') >= (history.get(scope) or {}).get('observed_at', ''):
                        history[scope] = previous_price | {'price_scope': scope}
                for scope, offer in scope_prices[store_id].items():
                    if offer.observed_at >= (history.get(scope) or {}).get('observed_at', ''):
                        context = offer_read_context(result, offer, native_reads)
                        history[scope] = price_example(offer, context.get('read_method'), context.get('scope'))
                entry['last_prices_by_scope'] = history
            data['branches'][key]=entry
        if len(data['branches'])>2000:
            ordered=sorted(data['branches'].items(),key=lambda kv:kv[1]['last_attempt']['observed_at'],reverse=True)
            data['branches']=dict(ordered[:2000])
        temp=self.path.with_suffix('.tmp')
        fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
        with os.fdopen(fd,'w') as f:
            os.fchmod(f.fileno(),0o600)
            json.dump(data,f,ensure_ascii=False)
        temp.replace(self.path)
