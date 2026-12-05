"""Public catalog evidence retained locally; no cookies or raw account responses."""
import json
import os
import fcntl
import time
from pathlib import Path

from .coverage_scope import direct_price_sample
from .offer_state import timestamp
from .preferences import EXCLUDED_SALES_CHANNELS, EXCLUDED_SOURCES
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
                    entry.pop('last_direct_price_example', None)
                    if entry.get('last_attempt', {}).get('state') == 'offers':
                        entry['last_attempt']['state'] = 'not_checked'
                data['version'] = 2
            return data
    except (OSError,ValueError,AttributeError):
        pass
    return {'version':2,'branches':{},'networks':{}}


class CoverageJournal:
    def __init__(self,runtime):
        self.path=Path(runtime)/'coverage-observations.json'

    @property
    def data(self):
        return load_journal(self.path)

    def record(self,request,result):
        if result.cache_hit or result.source in EXCLUDED_SOURCES:return
        fd = os.open(self.path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._record(request, result, self.data)

    @staticmethod
    def _price_sample(offer, scope):
        sample = {k:getattr(offer,k) for k in ('id','name','price_rub','price_basis','sales_channel','observed_at',
                                             'url','price_is_reference_only','price_context_method')}
        if isinstance(scope,str) and scope:
            sample['catalog_scope'] = scope
        if offer.price_valid_until:
            sample['price_valid_until'] = offer.price_valid_until
        if offer.quantity_promotion and offer.quantity_promotion.valid_until:
            sample['quantity_promotion'] = {'valid_until':offer.quantity_promotion.valid_until}
        return sample

    def _record(self,request,result,data):
        from .magnit_coverage_recovery import recover_legacy_magnit_promotions

        recover_legacy_magnit_promotions(data,self.path.parent/'promotion-jobs.sqlite3')
        source=result.source
        if result.observed_at >= data['networks'].get(source, {}).get('observed_at', ''):
            data['networks'][source]={
                'status':result.status,'observed_at':result.observed_at,'query':request.query,
                'address':request.location.address,'radius_m':request.location.radius_m,
                'read_method':result.read_method,'truncated':result.truncated,'error_code':result.error_code}
        # Only a priced, store-scoped offer supplies price evidence. A store
        # directory, access probe or generic brand catalog cannot supply it.
        priced, direct_prices = {}, {}
        clock = time.time()
        scope = result.browser_evidence.get('scope') or result.browser_evidence.get('catalog_scope')
        if result.status in {'ok','partial'} and result.read_method in {'api','native_browser','pomerado'}:
            for offer in result.offers:
                store=offer.store
                if (offer.price_is_reference_only or offer.cache_hit or getattr(offer,'price_audience',None)=='personal'
                    or offer.source!=source or offer.sales_channel in EXCLUDED_SALES_CHANNELS or
                    not offer.store_context_verified or offer.fulfillment!='pickup' or not store or
                    not store.id or not store.address or store.latitude is None or store.longitude is None):continue
                if store.id not in priced or offer.observed_at>priced[store.id].observed_at:priced[store.id]=offer
                sample = self._price_sample(offer,scope)
                if candidate := direct_price_sample({'source':source,'last_price_example':sample,
                        'last_direct_price_example':direct_prices.get(store.id)},now=clock):
                    direct_prices[store.id] = candidate
        stores={s.id:s for s in result.stores if s.id and s.address and s.latitude is not None and s.longitude is not None}
        stores.update({key:offer.store for key,offer in priced.items()})
        states={str(b.get('store_id')):b.get('state') for b in result.browser_evidence.get('branches',[])
                if isinstance(b,dict) and b.get('store_id') is not None}
        scans={str(b['store_id']):{**b['scan'],'observed_at':b.get('observed_at') or result.observed_at}
               for b in result.browser_evidence.get('branches',[])
               if isinstance(b,dict) and b.get('store_id') is not None and isinstance(b.get('scan'),dict)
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
            if result.observed_at >= (prior.get('last_attempt') or {}).get('observed_at', ''):
                entry['last_attempt']=attempt
                if store:entry['store']=store.model_dump()
            if store_id in scans and scans[store_id]['observed_at'] >= (prior.get('last_promotion_scan') or {}).get('observed_at', ''):
                entry['last_promotion_scan']=scans[store_id]
            if state in {'offers','no_matches','read_no_discounts','empty_catalog'} and result.observed_at >= (prior.get('last_catalog_read') or {}).get('observed_at', ''):
                entry['last_catalog_read']=attempt
            previous_direct = direct_price_sample({**prior,'source':source},now=clock)
            observed_direct = direct_prices.get(store_id)
            if observed_direct and (not previous_direct or timestamp(observed_direct['observed_at'])>=timestamp(previous_direct['observed_at'])):
                entry['last_direct_price_example'] = observed_direct
            elif previous_direct:
                entry['last_direct_price_example'] = previous_direct
            if store_id in priced and priced[store_id].observed_at >= (prior.get('last_price_example') or {}).get('observed_at', ''):
                entry['last_price_example'] = self._price_sample(priced[store_id],scope)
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
