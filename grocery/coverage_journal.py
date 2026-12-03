"""Public catalog evidence retained locally; no cookies or raw account responses."""
import json
import os
import fcntl
from pathlib import Path

from .preferences import sales_scope_allowed
from .discounts import price_is_current
from .normalize import distance
from .ranking import normalized_address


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
            return data
    except (OSError,ValueError,AttributeError):
        pass
    return {'version':2,'branches':{},'networks':{}}


def price_example(offer):
    return {key:getattr(offer,key) for key in ('id','name','price_rub','price_basis',
        'sales_channel','observed_at','url','price_is_reference_only','price_context_method')}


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
        source=result.source
        if result.observed_at >= data['networks'].get(source, {}).get('observed_at', ''):
            data['networks'][source]={
                'status':result.status,'observed_at':result.observed_at,'query':request.query,
                'address':request.location.address,'radius_m':request.location.radius_m,
                'read_method':result.read_method,'truncated':result.truncated,'error_code':result.error_code}
            if channel := result.browser_evidence.get('catalog_channel'):
                data['networks'][source]['sales_channel'] = channel
        # Only a priced, store-scoped offer supplies price evidence. A store
        # directory, access probe or generic brand catalog cannot supply it.
        priced={}
        channel_prices={}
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
        stores={s.id:s for s in result.stores if s.id and s.address and s.latitude is not None and s.longitude is not None}
        stores.update({key:offer.store for key,offer in priced.items()})
        branches=[b for b in result.browser_evidence.get('branches',[])
                  if isinstance(b,dict) and b.get('store_id') is not None
                  and sales_scope_allowed(source, b.get('sales_channel'))]
        states={str(b['store_id']):b.get('state') for b in branches}
        branch_channels={str(b['store_id']):b['sales_channel'] for b in branches if b.get('sales_channel')}
        scans={str(b['store_id']):{**b['scan'],'observed_at':b.get('observed_at') or result.observed_at}
               for b in branches if isinstance(b.get('scan'),dict)
               and b['scan'].get('pages_read', 0) > 0}
        for store_id in set(priced)|set(states):
            state=states.get(store_id)
            if store_id in priced:state='offers'
            elif state == 'offers':state='prices_hidden'
            if state not in {'offers','no_matches','read_no_discounts','unavailable','unmapped','not_checked','prices_hidden',
                             'empty_catalog','context_mismatch','prices_unpublished'}:continue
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
                        or result.observed_at <= (prior.get('last_attempt') or {}).get('observed_at','')):
                    continue
                prior = {'location_changed_at':result.observed_at,'previous_address':previous['address']}
            entry={**prior,'source':source,'store_id':store_id}
            attempt={'state':state,'observed_at':result.observed_at,'query':request.query}
            channel = priced[store_id].sales_channel if store_id in priced else branch_channels.get(store_id)
            if channel:
                attempt['sales_channel'] = channel
            if result.observed_at >= (prior.get('last_attempt') or {}).get('observed_at', ''):
                entry['last_attempt']=attempt
                if store:entry['store']=store.model_dump()
            if store_id in scans and scans[store_id]['observed_at'] >= (prior.get('last_promotion_scan') or {}).get('observed_at', ''):
                entry['last_promotion_scan']=scans[store_id]
            if state in {'offers','no_matches','read_no_discounts','empty_catalog'} and result.observed_at >= (prior.get('last_catalog_read') or {}).get('observed_at', ''):
                entry['last_catalog_read']=attempt
            if store_id in priced and priced[store_id].observed_at >= (prior.get('last_price_example') or {}).get('observed_at', ''):
                entry['last_price_example']=price_example(priced[store_id])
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
                        history[channel] = price_example(offer)
                entry['last_prices_by_channel'] = history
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
