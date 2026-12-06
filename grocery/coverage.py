"""A finite audit of known branches. No inferred 100% denominator or price freshness."""
import json
import math
from collections import Counter
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from .coverage_journal import load_journal
from .coverage_scope import PRICE_LABELS, price_scope
from .normalize import distance
from .preferences import (EXCLUDED_SALES_CHANNELS, EXCLUDED_SOURCES, DEFERRED_CONNECTION_SOURCES,
                          sales_scope_allowed, source_policy)
from .ranking import normalized_address


PRICE_EVIDENCE = {'sample_prices', 'historical_sample'}
PRICE_SCOPE_LABELS = {
    'dixy_http_address_card': 'Дикси · адресная карточка сайта',
    'vkusvill_base_basket': '«Базовая корзина»: цена по правилу сети для Москвы + остаток филиала; только товары, названные в правиле',
    'edadeal': 'Опубликованные акции Едадила',
    'fasol_promotions': 'Опубликованные акции ценового региона',
    'retailer_branch_promotion_feed': 'Опубликованные акции «Ярче!»',
}


def branch_groups(rows):
    """Group records by the canonical identity already verified by the audit."""
    groups = {}
    indexed = {(row['source'], str(row['id'])): row for row in rows}
    for row in rows:
        root = row
        seen = set()
        while root.get('canonical_store_id'):
            key = (root['source'], str(root['id']))
            target = indexed.get((root['source'], str(root['canonical_store_id'])))
            if key in seen or target is None:
                root = row
                break
            seen.add(key)
            root = target
        groups.setdefault((root['source'], str(root['id'])), []).append(row)
    return groups


def closure_for_goal(group):
    """Exclude reported closures only while no conflicting or newer evidence exists."""
    observations = [r.get('closure_observation') or r.get('operation_observation') or {} for r in group]
    if any(o.get('status') == 'conflicting' for o in observations):
        return None
    closed = [o for o in observations if o.get('status') in {'reported_closed', 'corroborated_closed'}]
    if not closed:
        return None
    try:
        latest = max(closed, key=lambda o: datetime.fromisoformat((o.get('checked_at') or o['observed_at']).replace('Z', '+00:00')))
        stamp = datetime.fromisoformat((latest.get('checked_at') or latest['observed_at']).replace('Z', '+00:00'))
        if any(r.get('has_dated_price_example') and datetime.fromisoformat(r['observed_at'].replace('Z', '+00:00')) > stamp for r in group):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return latest


def apply_verified_map_identities(rows, aliases):
    """Keep map records visible and attach only reviewed exact-store identities.

    The evidence file binds both coordinates and the retailer's full address.
    A moved/renamed catalog record invalidates the link. This is record
    reconciliation, not a new connector or a fresh price observation.
    """
    indexed = {(r['source'], str(r['id'])): r for r in rows}
    for proof in aliases:
        source = proof.get('source')
        row = indexed.get((source, str(proof.get('record_id'))))
        target = indexed.get((source, str(proof.get('catalog_store_id'))))
        if not row or not target or str(target['id']).startswith('osm:'):
            continue
        method = proof.get('verification_method')
        is_map = str(row['id']).startswith('osm:')
        if is_map:
            if method == 'reviewed_same_building_and_current_business_card':
                business = proof.get('independent_business') or {}
                if (proof.get('both_points_in_building') is not True or
                        proof.get('unique_catalog_store_in_building') != target['id'] or
                        business.get('status') != 'open' or not business.get('address') or
                        not str(business.get('url', '')).startswith('https://yandex.ru/maps/org/') or
                        not proof.get('resolution_note')):
                    continue
            elif method != 'osm_point_within_addressed_building_and_unique_same_brand_catalog_address':
                continue
        else:
            if method not in {'reviewed_native_and_publisher_same_branch_address',
                              'reviewed_provider_id_reassignment_same_branch_address'}:
                continue
            if normalized_address(row.get('address')) != normalized_address(proof.get('record_address')):
                continue
            if (method == 'reviewed_provider_id_reassignment_same_branch_address'
                    and normalized_address(row.get('address')) != normalized_address(target.get('address'))):
                continue
        if (target.get('identity_conflict') or row.get('identity_conflict') or
                normalized_address(target.get('address')) != normalized_address(proof.get('catalog_address'))):
            continue
        coordinates = [(row, 'map_'), (target, 'catalog_')]
        if any(r.get('latitude') is None or r.get('longitude') is None or
               proof.get(prefix + 'latitude') is None or proof.get(prefix + 'longitude') is None or
               distance(r['latitude'], r['longitude'], proof[prefix + 'latitude'], proof[prefix + 'longitude']) > 5
               for r, prefix in coordinates):
            continue
        row['verified_identity'] = proof
        row['canonical_store_id'] = target['id']
        row['resolved_address'] = target['address']
        row['identity_status'] = 'verified_map_alias' if is_map else 'verified_channel_alias'
        row['canonical_has_dated_price_example'] = has_price_example(target)
        row['canonical_observed_at'] = target.get('observed_at')


def merge_locator_aliases(rows):
    """Avoska's locator used two prefixes for the same official store ID.

    Require both the native ID and the exact address/coordinates. A nearby OSM
    point or a shared street address alone is not a reason to transfer prices.
    """
    indexed = {(r['source'], str(r['id'])): r for r in rows}
    removed = set()
    for row in rows:
        code = str(row['id'])
        if row['source'] != 'avoska' or not code.startswith('map:'):
            continue
        other = indexed.get(('avoska', 'official:' + code.removeprefix('map:')))
        if (not other or normalized_address(row.get('address')) != normalized_address(other.get('address'))
                or any(row.get(k) is None or row[k] != other.get(k) for k in ('latitude', 'longitude'))):
            continue
        aliases = sorted(set(row.get('identity_aliases', []) + other.get('identity_aliases', []) + [code, other['id']]))
        # Preserve locator provenance and the latest observation, rather than
        # deleting an unpriced record and silently changing the denominator.
        merged = {**row, **other, 'identity_aliases': aliases}
        if not merged.get('url'):
            merged['url'] = row.get('url')
        if other.get('evidence') == 'queried' and row.get('evidence') == 'official_locator':
            merged['evidence'] = 'official_locator'
        if has_price_example(row) and (not has_price_example(other) or
                datetime.fromisoformat(row['observed_at'].replace('Z', '+00:00')) >
                datetime.fromisoformat(other['observed_at'].replace('Z', '+00:00'))):
            for key in ('evidence', 'observed_at', 'last_price_example', 'catalog_scope', 'url'):
                if key in row:merged[key] = row[key]
        merged['price_evidence_by_scope'] = {}
        remember_price_scopes(merged, [
            *row.get('price_evidence_by_scope', {}).values(),
            *other.get('price_evidence_by_scope', {}).values(),
        ])
        other.update(merged)
        removed.add(('avoska', code))
    return [r for r in rows if (r['source'], str(r['id'])) not in removed]


def has_price_example(row):
    if row.get('evidence') not in PRICE_EVIDENCE or not isinstance(row.get('observed_at'), str):
        return False
    example = row.get('last_price_example') or {}
    price = example.get('price_rub')
    if (not sales_scope_allowed(row.get('source'), example.get('sales_channel')) or
            example.get('price_audience') == 'personal' or
            isinstance(price, bool) or not isinstance(price, (float, int)) or
            not math.isfinite(price) or price <= 0 or not example.get('id') or
            not example.get('name') or example.get('price_is_reference_only') is not False):
        return False
    try:
        stamp = datetime.fromisoformat(row['observed_at'].replace('Z', '+00:00'))
        observed = datetime.fromisoformat(str(example.get('observed_at', '')).replace('Z', '+00:00'))
        return stamp.tzinfo is not None and stamp == observed and stamp <= datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


def remember_price_scopes(row, samples):
    history = row.setdefault('price_evidence_by_scope', {})
    for sample in samples:
        candidate = {'source': row['source'], 'evidence': 'sample_prices',
                     'observed_at': sample.get('observed_at'), 'last_price_example': sample}
        if not has_price_example(candidate):
            continue
        kind = price_scope(row['source'], sample.get('sales_channel'), sample.get('price_context_method'),
                           sample.get('scope') or sample.get('catalog_scope'))
        previous = history.get(kind)
        if previous is None or datetime.fromisoformat(sample['observed_at']) > datetime.fromisoformat(previous['observed_at']):
            history[kind] = dict(sample)


def describe_price_scopes(row, clock):
    scopes = {} if row.get('identity_conflict') else row['price_evidence_by_scope']
    for sample in scopes.values():
        stamp = datetime.fromisoformat(sample['observed_at'])
        sample['within_24h'] = 0 <= (clock - stamp).total_seconds() <= 86400
        sample['validity'] = 'unknown'
        if until := sample.get('price_valid_until'):
            try:
                expires = datetime.fromisoformat(until)
                if expires.tzinfo is not None:
                    sample['validity'] = 'within_published_period' if clock < expires else 'expired'
            except (TypeError, ValueError):
                pass
    row['price_evidence_by_scope'] = scopes
    promo_read = row.get('last_promotion_read') or {}
    promo_observed = promo_read.get('state') in {'offers', 'no_matches', 'read_no_discounts', 'empty_catalog'}
    only_promos = (bool(scopes) and scopes.keys() == {'promotions'}) or (not scopes and promo_observed)
    catalog_read = row.get('last_catalog_read') or {}
    if catalog_read.get('price_scope') in {'branch_catalog','online_pickup'} or row.get('identity_conflict'):
        only_promos = False
    row['assortment_scope'] = 'promotions' if only_promos else 'not_proven_complete'


def summarize_scoped_prices(groups):
    counts = dict.fromkeys(PRICE_LABELS, 0)
    recent_branch_catalog = promotions_only = 0
    catalog_reads = promotions_reads = 0
    for group in groups:
        kinds = set()
        recent = False
        for row in group:
            evidence = row['price_evidence_by_scope']
            kinds.update(evidence)
            direct = evidence.get('branch_catalog') or {}
            recent |= direct.get('within_24h', False) and direct.get('validity') != 'expired'
        for kind in kinds:
            counts[kind] += 1
        recent_branch_catalog += recent
        promotions_only += kinds == {'promotions'}
        catalog_reads += any((row.get('last_catalog_read') or {}).get('price_scope') == 'branch_catalog'
                             and not row.get('identity_conflict') for row in group)
        promotions_reads += any((row.get('last_promotion_read') or {}).get('state')
                                in {'offers', 'no_matches', 'read_no_discounts', 'empty_catalog'}
                                and not row.get('identity_conflict') for row in group)
    return {
        'with_dated_prices_by_scope': counts,
        'with_branch_catalog_price_within_24h': recent_branch_catalog,
        'with_promotions_only': promotions_only,
        'without_branch_catalog_prices': len(groups) - counts['branch_catalog'],
        'with_branch_catalog_read': catalog_reads,
        'with_promotion_read': promotions_reads,
    }


def channel_examples(entry):
    examples = []
    current = entry.get('last_price_example')
    if isinstance(current, dict):
        examples.append(current)
    for channel, sample in (entry.get('last_prices_by_channel') or {}).items():
        if isinstance(sample, dict) and sample.get('sales_channel', channel) == channel:
            examples.append({**sample, 'sales_channel':channel})
    for sample in (entry.get('last_prices_by_scope') or {}).values():
        if isinstance(sample, dict):
            examples.append(sample)
    return examples


def project_excluded_channel_evidence(row, examples):
    """Keep the branch and identify excluded observations without publishing their prices."""
    excluded = set(row.get('excluded_sales_channels') or ())
    excluded.update(sample['sales_channel'] for sample in examples
                    if sample.get('sales_channel') in EXCLUDED_SALES_CHANNELS)
    if history := row.get('last_prices_by_channel'):
        row['last_prices_by_channel'] = {channel:sample for channel,sample in history.items()
                                         if channel not in EXCLUDED_SALES_CHANNELS}
    if history := row.get('last_prices_by_scope'):
        row['last_prices_by_scope'] = {kind:sample for kind,sample in history.items()
                                       if isinstance(sample,dict) and sample.get('sales_channel') not in EXCLUDED_SALES_CHANNELS}
    for key in ('last_attempt', 'last_catalog_read', 'last_promotion_read', 'last_promotion_scan', 'stock_sample'):
        sample = row.get(key) or {}
        if sample.get('sales_channel') in EXCLUDED_SALES_CHANNELS:
            excluded.add(sample['sales_channel'])
            row.pop(key, None)
    price = row.get('last_price_example') or {}
    if price.get('sales_channel') in EXCLUDED_SALES_CHANNELS:
        row.pop('last_price_example', None)
        if row.get('evidence') in PRICE_EVIDENCE:
            row.update(evidence='queried', observed_at=None)
            row.pop('catalog_scope', None)
        if row.get('url') == price.get('url'):
            row.pop('url', None)
    if excluded:
        row['excluded_sales_channels'] = sorted(excluded)


def merge_price_examples(row, samples):
    stamp = datetime.fromisoformat(row['observed_at']) if has_price_example(row) else None
    best = None
    for sample in samples:
        candidate = {'source':row['source'], 'evidence':'sample_prices',
                     'observed_at':sample.get('observed_at'), 'last_price_example':sample}
        if not has_price_example(candidate):
            continue
        observed = datetime.fromisoformat(candidate['observed_at'])
        if stamp is None or observed >= stamp:
            stamp, best = observed, candidate
    if not best:
        return False
    example = best['last_price_example']
    channel = example.get('sales_channel')
    method = example.get('price_context_method')
    kind = price_scope(row['source'], channel, method, example.get('scope') or example.get('catalog_scope'))
    label = PRICE_SCOPE_LABELS.get(method) or PRICE_SCOPE_LABELS.get(channel) or PRICE_LABELS[kind]
    row.update(best, url=example.get('url') or '', catalog_scope=label)
    return True


def merge_observations(data,journal):
    """Overlay exact branch identities, without borrowing another branch's prices."""
    for row in data['stores']:
        row['price_evidence_by_scope'] = {}
        samples = channel_examples(row)
        observed = row.get('last_price_example')
        # A legacy directory row is not a price observation, even if it carries stray metadata.
        eligible = ([sample for sample in samples if sample is not observed or has_price_example(row)]
                    if row.get('evidence') in PRICE_EVIDENCE else [])
        had_excluded_price = (row.get('last_price_example') or {}).get('sales_channel') in EXCLUDED_SALES_CHANNELS
        project_excluded_channel_evidence(row, samples)
        remember_price_scopes(row, eligible)
        if had_excluded_price:
            merge_price_examples(row, samples)
    if data.get('latitude') is None or data.get('longitude') is None:return
    indexed={(r['source'],str(r['id'])):r for r in data['stores']}
    for entry in journal.get('branches',{}).values():
        store=entry.get('store') or {};source=entry.get('source');code=entry.get('store_id')
        if not source or not code or store.get('latitude') is None or store.get('longitude') is None:continue
        metres=distance(data['latitude'],data['longitude'],store['latitude'],store['longitude'])
        row=indexed.get((source,str(code)))
        moved = (row and entry.get('location_changed_at') and
                 normalized_address(store.get('address'))!=normalized_address(row.get('address')))
        if metres>data['radius_m']:
            if moved:
                data['stores'].remove(row)
                del indexed[(source,str(code))]
            continue
        if (row and not moved and normalized_address(row.get('address')) and normalized_address(store.get('address'))
                and normalized_address(row['address']) != normalized_address(store['address'])
                and row.get('latitude') is not None and row.get('longitude') is not None
                and distance(row['latitude'], row['longitude'], store['latitude'], store['longitude']) > 30):
            row['identity_conflict'] = True
            continue
        if moved:
            for key in ('last_price_example','last_prices_by_channel','last_prices_by_scope','last_catalog_read','last_promotion_read',
                        'last_promotion_scan','operation_observation','closure_observation','stock_sample'):
                row.pop(key,None)
            row.update(address=store['address'],latitude=store['latitude'],longitude=store['longitude'],
                       distance_m=metres,evidence='queried',observed_at=None,
                       location_changed_at=entry['location_changed_at'],price_evidence_by_scope={})
        if row is None:
            row=dict(source=source,id=str(code),address=store['address'],latitude=store['latitude'],
                longitude=store['longitude'],distance_m=metres,evidence='queried',observed_at=None)
            data['stores'].append(row);indexed[(source,str(code))]=row
        # Preserve the branch's own banner (e.g. Заряд от Магнита), not only
        # the adapter's parent chain name. This does not create price evidence.
        if store.get('name'):
            row['name'] = store['name']
        examples = channel_examples(entry)
        excluded_attempts = []
        for key in ('last_attempt','last_catalog_read','last_promotion_read','last_promotion_scan'):
            attempt = entry.get(key) or {}
            if attempt.get('sales_channel') in EXCLUDED_SALES_CHANNELS:
                excluded_attempts.append(attempt)
            elif attempt:
                row[key] = attempt
        project_excluded_channel_evidence(row, examples + excluded_attempts)
        remember_price_scopes(row, examples)
        if merge_price_examples(row, examples):
            row.update(address=store['address'],latitude=store['latitude'],longitude=store['longitude'],
                       distance_m=metres)
    data['stores'].sort(key=lambda r:(r['source'],r['distance_m'],str(r['id'])))


def saved_check(entry):
    if not entry or not entry.get('observed_at') or entry.get('sales_channel') in EXCLUDED_SALES_CHANNELS:return None
    labels={'ok':'Каталог прочитан','partial':'Прочитана часть каталога','error':'Не удалось прочитать',
        'network_blocked':'Сайт отказал в доступе','needs_login':'Требуется вход',
        'unsupported_region':'Нет подключённого каталога в радиусе','disabled':'Не подключён'}
    if entry.get('price_scope') == 'promotions':
        labels.update(ok='Лента акций прочитана', partial='Проверена выдача акций')
    try:
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(entry['observed_at'].replace('Z','+00:00'))).total_seconds()
    except (ValueError,TypeError):return None
    return dict(status=labels.get(entry.get('status'),'Статус неизвестен'),observed_at=entry['observed_at'],
        query=entry.get('query'),stale=age>300,persisted=True,address=entry.get('address'),radius_m=entry.get('radius_m'),
        price_scope=entry.get('price_scope'))


def describe_network_check(info, saved, inventory):
    if info.get('observed_at'):
        check = {'status':info.get('readiness_label'), 'observed_at':info['observed_at'],
                 'query':info.get('checked_query'), 'message':info.get('message'),
                 'stale':info.get('data_stale', False), 'address':info.get('checked_address'),
                 'radius_m':info.get('checked_radius_m'),
                 'price_scope':price_scope(info.get('id') or info.get('source'),
                                           declared_scope=info.get('catalog_scope'))}
    else:
        check = saved_check(saved)
    if check and check.get('address') and inventory.get('address') and check.get('radius_m') is not None:
        check['matches_inventory_zone'] = (
            normalized_address(check['address']) == normalized_address(inventory['address'])
            and check['radius_m'] == inventory.get('radius_m'))
    return check


def attach_avokado_directory(rows, runtime):
    from .avokado_directory import DIRECTORY_PAGE, DIRECTORY_URL, DIRECTORY_SCOPE

    filename = 'avokado-official-directory.json'
    local = runtime / filename
    try:
        evidence = json.loads((local if local.is_file() else Path(__file__).with_name(filename)).read_text())
    except (OSError,ValueError):
        return None
    if (not isinstance(evidence,dict) or evidence.get('source')!='avokado'
            or evidence.get('scope')!=DIRECTORY_SCOPE or evidence.get('source_url')!=DIRECTORY_URL
            or evidence.get('source_page')!=DIRECTORY_PAGE or not isinstance(evidence.get('cross_checks'),list)):
        return None
    published_rows, moscow_rows = evidence.get('published_rows'), evidence.get('explicit_moscow_rows')
    if type(published_rows) is not int or type(moscow_rows) is not int or not 0 <= moscow_rows <= published_rows:
        return None
    try:
        stamp = evidence['observed_at']
        observed_at = datetime.fromisoformat(stamp)
        if observed_at.tzinfo is None or observed_at > datetime.now(timezone.utc):
            return None
    except (KeyError,TypeError,ValueError):
        return None

    audited = {}
    for check in evidence['cross_checks']:
        if not isinstance(check,dict) or not isinstance(record_id := check.get('record_id'),str):
            continue
        audited[record_id] = {} if record_id in audited else check
    status_counts = Counter()
    for row in rows:
        if row['source']!='avokado' or row.get('identity_conflict'):
            continue
        check = audited.get(str(row['id']),{})
        state = check.get('state')
        candidates = check.get('candidates')
        if (row.get('address')!=check.get('address') or state not in {
                'matched','same_building_candidate','different_building','not_listed','ambiguous'}
                or not isinstance(candidates,list) or (state=='matched' and len(candidates)!=1)
                or any(not isinstance(item,dict) or not isinstance(item.get('code'),str)
                       or not item['code'].isascii() or not item['code'].isdecimal()
                       or not isinstance(item.get('address'),str) or not isinstance(item.get('hours'),str)
                       for item in candidates)):
            continue
        row['official_directory_check'] = dict(state=state,observed_at=stamp,source_url=DIRECTORY_PAGE,candidates=candidates)
        status_counts[state] += 1
    return {'scope':DIRECTORY_SCOPE,'source_url':DIRECTORY_PAGE,'observed_at':stamp,
            'published_rows':published_rows,'explicit_moscow_rows':moscow_rows,
            'checks_by_status':dict(sorted(status_counts.items()))}


def coverage_inventory(sources=(), observations=None, *, runtime=None):
    runtime = runtime if runtime is not None else Path(__file__).resolve().parents[1]/'.runtime'
    local = runtime/'coverage-home-3km.json'
    data=json.loads((local if local.is_file() else Path(__file__).with_name('coverage-home-3km.json')).read_text())
    # Dated branch examples cannot establish an assortment denominator.
    data.update(catalog_complete=False, coverage_percent=None)
    journal=observations if observations is not None else load_journal(runtime/'coverage-observations.json')
    merge_observations(data,journal)
    data['excluded_store_records'] = [dict(r, exclusion_reason=EXCLUDED_SOURCES[r['source']])
        for r in data['stores'] if r['source'] in EXCLUDED_SOURCES]
    data['stores'] = [r for r in data['stores'] if r['source'] not in EXCLUDED_SOURCES]
    data['stores'] = merge_locator_aliases(data['stores'])
    # One native ID is one record; conflicting addresses remain visible rather
    # than silently growing the denominator or borrowing the cheapest price.
    indexed = {}
    conflicts = []
    clock = datetime.now(timezone.utc)
    for row in data['stores']:
        key = (row['source'], str(row['id']))
        if key in indexed:
            if row.get('address') != indexed[key].get('address'):
                conflicts.append({'source': key[0], 'store_id': key[1],
                    'addresses': [indexed[key].get('address'), row.get('address')]})
                indexed[key]['identity_conflict'] = True
        else:
            indexed[key] = row
    data['stores'] = list(indexed.values())
    data['identity_conflicts'] = conflicts
    alias_path = Path(__file__).with_name('verified-store-identities.json')
    aliases = json.loads(alias_path.read_text()) if alias_path.exists() else []
    apply_verified_map_identities(data['stores'], aliases)
    data.pop('avokado_directory',None)
    for row in data['stores']:
        row.pop('official_directory_check',None)
    if directory := attach_avokado_directory(data['stores'],runtime):
        data['avokado_directory'] = directory
    if not sources:
        from .providers import SOURCE_CATALOG
        sources = SOURCE_CATALOG
    registry={s.get('id') or s.get('source'):s for s in sources}
    policies={source:source_policy(source, info) for source,info in registry.items()}
    hint_path = Path(__file__).with_name('unverified-store-hints.json')
    hints = {(r['source'], r['id']): r for r in json.loads(hint_path.read_text())} if hint_path.exists() else {}
    for row in data['stores']:
        if (row['source'],row['id']) in hints:row['unverified_location_hint']=hints[(row['source'],row['id'])]
        row['policy']=policies.get(row['source']) or source_policy(row['source'])
        row['has_dated_price_example'] = has_price_example(row) and not row.get('identity_conflict', False)
        row['price_gap'] = not row['has_dated_price_example']
        describe_price_scopes(row, clock)
        row['identity_status'] = ('conflict' if row.get('identity_conflict') else
            ('verified_map_alias' if str(row['id']).startswith('osm:') else 'verified_channel_alias')
            if row.get('verified_identity') else 'map_candidate' if row['evidence'] == 'map_candidate' else 'source_record')
    chains=[]
    for source in sorted({s['source'] for s in data['stores']}):
        rows=[s for s in data['stores'] if s['source']==source];info=registry.get(source,{})
        policy = rows[0]['policy']
        known = {str(row['id']): row for row in rows if not row.get('identity_conflict')}
        branch_checks = [check for check in info.get('branch_checks') or []
                         if isinstance(check, dict) and (target := known.get(str(check.get('store_id'))))
                         and (not check.get('address') or not target.get('address')
                              or normalized_address(check['address']) == normalized_address(target['address']))]
        chains.append({'source':source,'name':info.get('name',source),'known_points':len(rows),
            'point_evidence':dict(Counter(s['evidence'] for s in rows)),
            'catalog_implemented':bool(info.get('catalog_implemented')),
            'readiness':info.get('readiness','not_checked'),'reason':info.get('reason','Каталог не подключён.'),
            'price_samples_are_historical':True, 'audit_history':data.get('coverage_issues',{}).get(source),
            'audit':{'issue':policy['catalog_scope'],
                'next_step':'Свежие проверки и непрочитанные страницы указаны отдельно; полнота ассортимента не подтверждена.'},
            'policy':policy,
            'price_example_points':sum(s['has_dated_price_example'] for s in rows),
            'without_price_example_points':sum(s['price_gap'] for s in rows),
            'full_assortment_verified':False,
            'promotions_only_points':sum(s['assortment_scope']=='promotions' for s in rows),
            'current_branch_checks':branch_checks,
            'last_check':describe_network_check(info, journal.get('networks',{}).get(source), data)})
    data['chains']=chains;data['chain_count']=len(chains);data['point_count']=len(data['stores'])
    data['audit_progress'] = {
        'basis':'known_inventory_records_not_all_real_stores',
        'known_points':len(data['stores']),
        'points_with_dated_price_examples':sum(s['has_dated_price_example'] for s in data['stores']),
        'points_without_price_examples':sum(s['price_gap'] for s in data['stores']),
        'map_candidates':sum(s['evidence']=='map_candidate' for s in data['stores']),
        'networks_with_price_examples':sum(c['price_example_points']>0 for c in chains),
        'networks_without_price_examples':sum(c['price_example_points']==0 for c in chains),
        'full_assortment_verified_networks':0,
        'note':'Примеры цен имеют свои даты; это история проверок, не текущая доступность и не процент полного покрытия.'}
    # Keep the original inventory denominator, including unresolved map points.
    # The narrower source-record count is diagnostic, not a replacement metric.
    stats = data['audit_progress']
    stats['user_excluded_records'] = len(data['excluded_store_records'])
    stats['inventory_records_including_user_exclusions'] = len(data['stores']) + len(data['excluded_store_records'])
    priced = stats['points_with_dated_price_examples']
    total = stats['known_points']
    source_records = [r for r in data['stores'] if r['identity_status'] == 'source_record']
    stats['dated_price_example_percent'] = round(priced * 100 / total, 1) if total else None
    stats['target_percent'] = 100
    stats['additional_price_records_to_target'] = max(0, total - priced)
    stats['source_identity_records'] = len(source_records)
    stats['source_identity_records_with_price_examples'] = sum(r['has_dated_price_example'] for r in source_records)
    resolved_aliases = [r for r in data['stores'] if r.get('verified_identity') and str(r['id']).startswith('osm:')]
    stats['verified_duplicate_map_records'] = len(resolved_aliases)
    stats['verified_duplicate_map_records_with_price_examples'] = sum(bool(r.get('canonical_has_dated_price_example')) for r in resolved_aliases)
    stats['unresolved_map_candidates'] = sum(r['identity_status'] == 'map_candidate' for r in data['stores'])
    # Duplicates do not earn extra price coverage. Publish the reconciliation
    # alongside the unchanged raw denominator so the audit cannot hide gaps.
    unique_rows = [r for r in data['stores'] if r not in resolved_aliases]
    stats['records_after_verified_map_deduplication'] = len(unique_rows)
    stats['price_example_percent_after_verified_map_deduplication'] = round(
        sum(r['has_dated_price_example'] for r in unique_rows) * 100 / len(unique_rows), 1) if unique_rows else None
    groups = branch_groups(data['stores'])
    stats['verified_duplicate_channel_records'] = sum(r['identity_status'] == 'verified_channel_alias' for r in data['stores'])
    stats['unique_known_branches'] = len(groups)
    stats.update(summarize_scoped_prices(list(groups.values())))
    stats['unique_branches_with_dated_price_examples'] = sum(any(r['has_dated_price_example'] for r in group) for group in groups.values())
    stats['unique_branch_price_example_percent'] = round(stats['unique_branches_with_dated_price_examples'] * 100 / len(groups), 1) if groups else None
    stats['unique_branches_needed_for_target'] = max(0, len(groups) - stats['unique_branches_with_dated_price_examples'])
    latest_by_branch = {key: max(datetime.fromisoformat(r['observed_at'].replace('Z', '+00:00'))
        for r in group if r['has_dated_price_example'])
        for key, group in groups.items() if any(r['has_dated_price_example'] for r in group)}
    price_stamps = list(latest_by_branch.values())
    recent_branches = {key for key, stamp in latest_by_branch.items() if 0 <= (clock-stamp).total_seconds() <= 86400}
    stats['unique_price_examples_observed_within_24h'] = len(recent_branches)
    stats['unique_price_examples_older_than_24h'] = len(price_stamps)-stats['unique_price_examples_observed_within_24h']
    stats['oldest_unique_price_example_at'] = min(price_stamps).isoformat() if price_stamps else None
    stats['latest_unique_price_example_at'] = max(price_stamps).isoformat() if price_stamps else None
    deferred = DEFERRED_CONNECTION_SOURCES
    data.setdefault('coverage_goal', {})['deferred_sources'] = deferred
    excluded_closed = {}
    if data.get('coverage_goal', {}).get('exclude_reported_closed') is True:
        for key, group in groups.items():
            closure = closure_for_goal(group)
            if closure:
                excluded_closed[key] = closure
                for row in group:
                    row['goal_excluded_closed'] = True
    inactive_sources = {source:policy['coverage_scope'] for source,policy in policies.items()
                        if policy['coverage_scope'] in {'closed','redirected'}}
    eligible = {key:group for key,group in groups.items() if key[0] not in deferred and key[0] not in inactive_sources}
    mandatory = {key:group for key,group in eligible.items() if key not in excluded_closed}
    data['scope_exclusions'] = {
        'sales_channels':sorted(EXCLUDED_SALES_CHANNELS), 'inactive_sources':inactive_sources,
        'branches_with_excluded_channel_evidence':sum(
            any(row.get('excluded_sales_channels') for row in group) for group in groups.values()),
    }
    mandatory_priced = sum(any(r['has_dated_price_example'] for r in group) for group in mandatory.values())
    mandatory_recent = sum(key in recent_branches for key in mandatory)
    data['mandatory_progress'] = {
        **summarize_scoped_prices(list(mandatory.values())),
        'with_price_examples_within_24h': mandatory_recent,
        'known_branches': len(mandatory), 'with_dated_price_examples': mandatory_priced,
        'without_price_examples': len(mandatory) - mandatory_priced,
        'price_example_percent': round(mandatory_priced * 100 / len(mandatory), 1) if mandatory else None,
        'deferred_sources': deferred, 'deferred_branches': sum(key[0] in deferred for key in groups),
        'closed_or_redirected_channel_branches':sum(key[0] in inactive_sources for key in groups),
        'closed_branches_excluded': sum(key in eligible for key in excluded_closed),
        'closed_exclusions': [{'source':key[0], 'store_id':key[1], 'observation':value}
                              for key,value in excluded_closed.items() if key in eligible],
        'full_assortment_verified': False, 'scope_change_is_new_connection': False}
    for chain in chains:
        own = [group for key, group in groups.items() if key[0] == chain['source']]
        chain['mandatory'] = chain['source'] not in deferred and chain['source'] not in inactive_sources
        chain['unique_branches'] = len(own)
        chain['unique_branches_with_prices'] = sum(any(r['has_dated_price_example'] for r in group) for group in own)
        chain['unique_branches_without_prices'] = len(own) - chain['unique_branches_with_prices']
        required = [key for key in mandatory if key[0] == chain['source']]
        chain['mandatory_price_evidence'] = summarize_scoped_prices([mandatory[key] for key in required])
        chain['price_evidence'] = summarize_scoped_prices(own)
        chain['mandatory_branches'] = len(required)
        chain['mandatory_branches_without_prices'] = sum(key not in latest_by_branch for key in required)
        chain['mandatory_branches_with_prices'] = len(required) - chain['mandatory_branches_without_prices']
        chain['mandatory_branches_with_recent_prices'] = sum(key in recent_branches for key in required)
        chain['unique_branches_with_recent_prices'] = sum(key[0] == chain['source'] for key in recent_branches)
        chain['closed_branches_excluded'] = sum(key[0] == chain['source'] for key in excluded_closed)
    priority={source:i for i,source in enumerate(data.get('coverage_goal', {}).get(
        'priority_sources', ['pyaterochka','perekrestok','chizhik']))}
    data['next_steps']=[{'source':c['source'],'name':c['name'],
        'without_price_example_points':c['mandatory_branches_without_prices'] if c['mandatory'] else c['unique_branches_without_prices'], 'mandatory': c['mandatory'],
        'without_branch_catalog_prices':(c['mandatory_price_evidence'] if c['mandatory'] else c['price_evidence'])['without_branch_catalog_prices'],
        'issue':(c['audit'] or {}).get('issue') or c['reason'],
        'action':(c['audit'] or {}).get('next_step') or ('Сверить адреса и получить датированный пример цены каждого непрочитанного филиала.' if c['without_price_example_points'] else 'Проверить полноту ассортимента: пример цены её не доказывает.')}
        for c in sorted(chains,key=lambda c:(not c['mandatory'],
            c['mandatory_branches_without_prices']==0,priority.get(c['source'],len(priority)),
            -c['mandatory_branches_without_prices'],c['name']))]
    return data


def coverage_html(sources=(), observations=None, *, runtime=None):
    d=coverage_inventory(sources, observations=observations, runtime=runtime);parts=[]
    labels={'sample_prices':'Получен пример цен','historical_sample':'Цены получались ранее',
            'official_locator':'Есть в официальном списке; цены не проверены','queried':'Запрос выполнялся; примера цен нет',
            'map_candidate':'Точка карты; актуальность не подтверждена',
            'published_locator':'Есть в списке филиалов Едадила; цена пока не проверена',
            'inventory_only':'Остаток проверен; цена филиала не подтверждена'}
    for c in d['chains']:
        examples=c['unique_branches_with_prices'];gap=c['unique_branches_without_prices']
        priority_label = ('Обязательная сеть' if c['mandatory'] else
                          {'closed':'Канал закрыт', 'redirected':'Канал перенаправлен'}.get(
                              c['policy']['coverage_scope'], 'Отложено по твоему выбору'))
        if c['closed_branches_excluded']:
            priority_label += '. В задаче не учитываются закрытые по данным карты: '+str(c['closed_branches_excluded'])
        if c['mandatory']:
            source_summary = (f'{c["mandatory_branches_with_prices"]} из {c["mandatory_branches"]} обязательных с ценами'
                              f' · за 24 часа {c["mandatory_branches_with_recent_prices"]}'
                              f' · без цены {c["mandatory_branches_without_prices"]}')
        else:
            source_summary = (f'{examples} из {c["unique_branches"]} с ценами'
                              f' · за 24 часа {c["unique_branches_with_recent_prices"]} · без цены {gap}')
        evidence = c['mandatory_price_evidence'] if c['mandatory'] else c['price_evidence']
        source_summary += (f' · прямой каталог {evidence["with_dated_prices_by_scope"]["branch_catalog"]}'
                           f' · только примеры акций {evidence["with_promotions_only"]}')
        parts.append(f'<details class="chain" data-name="{escape(c["name"],quote=True)}"><summary><b>{escape(c["name"])}</b><span>{source_summary}</span></summary><p>{priority_label}. Исходных записей: {c["known_points"]}.</p><p>{escape(c["reason"])}</p>')
        check=c.get('last_check')
        if check:
            header = ('Последний поиск сети в другой зоне' if check.get('matches_inventory_zone') is False
                      else 'Последний поиск сети')
            if check.get('price_scope') == 'promotions':
                header = header.replace('поиск сети', 'поиск акций сети')
            zone = ' · '+escape(check['address']) if check.get('address') else ''
            if check.get('radius_m') is not None:
                zone += ' · радиус '+escape(str(check['radius_m']))+' м'
            parts.append('<p class="lastcheck"><b>'+header+'</b> · '+escape(check.get('status') or 'Статус неизвестен')
                         +' · '+escape(check.get('query') or '')+'<small>'+escape(check['observed_at'])+zone
                         +(' · сохранённая история, требуется свежий поиск' if check.get('stale') else '')+'</small></p>')
        audit=c.get('audit') or {}
        if audit:
            parts.append('<div class="note"><b>Что мешает полному охвату</b><p>'+escape(audit.get('issue',''))+'</p><p>'+escape(audit.get('next_step',''))+'</p><small>'+escape(audit.get('checked_at') or 'Отдельная проверка пока не выполнена')+'</small></div>')
        parts.append('<table><thead><tr><th>До дома</th><th>Магазин</th><th>Что подтверждено</th></tr></thead><tbody>')
        for row in (row for row in d['stores'] if row['source']==c['source']):
            url=f'https://yandex.ru/maps/?pt={row["longitude"]},{row["latitude"]}&z=17&l=map'
            stamp=escape(row.get('observed_at') or 'Дата цен не известна')
            inventory=row.get('stock_sample') or {}
            stock_note=('<br>Проверка остатка: '+escape(inventory.get('name',''))+' — '+escape(inventory.get('published_stock') or 'неизвестен')+'; '+escape(inventory.get('observed_at') or '')) if inventory else ''
            source_url=row.get('url') or ''
            source_link=('<br><a href="'+escape(source_url,quote=True)+'" target="_blank" rel="noopener">Источник сведений</a>') if source_url.startswith(('http://','https://')) else ''
            if directory := row.get('official_directory_check'):
                labels = {'matched':'Адрес совпадает','same_building_candidate':'Есть уточнение помещения',
                          'different_building':'Адрес дома или строения отличается','not_listed':'Адрес не найден',
                          'ambiguous':'Несколько адресных кандидатов'}
                source_link += '<small><a href="'+escape(directory['source_url'],quote=True)+'" target="_blank" rel="noopener">Справочник «Авокадо»</a> · '+escape(labels[directory['state']])
                for candidate in directory['candidates']:
                    source_link += '<br>'+escape(candidate['code'])+' · '+escape(candidate['address'])
                source_link += '<br>'+escape(directory['observed_at'])+'</small>'
            hint = row.get('unverified_location_hint')
            if hint:
                hint_url = hint.get('url') or ''
                source_link += '<small>Ориентир · '+escape(hint['address_hint'])+'<br>'+escape(hint['basis'])+'</small>'
                if hint_url.startswith('https://'):
                    source_link += '<a href="'+escape(hint_url,quote=True)+'" target="_blank" rel="noopener">Источник проверки адреса</a>'
            operation = row.get('operation_observation') or {}
            if row.get('goal_excluded_closed'):
                source_link += '<br><b>Исключён из задачи: сообщение о закрытии. Запись сохранена.</b>'
            if operation:
                source_link += '<br><b>'+escape(operation.get('label') or 'Статус работы требует проверки')+'</b>'
                source_link += '<small>'+escape(operation.get('note') or '')+' · '+escape(operation.get('observed_at') or '')+'</small>'
                operation_url = operation.get('url') or ''
                if operation_url.startswith(('https://', 'http://')):
                    source_link += '<a href="'+escape(operation_url,quote=True)+'" target="_blank" rel="noopener">Сведения о работе магазина</a>'
            identity = row.get('verified_identity')
            if identity:
                source_link += '<br><b>Подтверждённый дубль:</b> '+escape(row['resolved_address'])+' · каталог '+escape(row['canonical_store_id'])
                source_link += '<small>'+((escape(identity['resolution_note'])+' ')
                    if identity.get('resolution_note') else
                    'Точка находится в здании с этим адресом; совпадает единственный филиал сети. '
                    if row['identity_status']=='verified_map_alias' else 'Два канала одного филиала: адрес и координаты сопоставлены; цены каналов не подменяют друг друга. ')
                source_link += ('У филиала есть пример цены от '+escape(row.get('canonical_observed_at') or '') if row.get('canonical_has_dated_price_example') else 'Цена филиала пока не получена.')+'</small>'
            if row.get('excluded_sales_channels'):
                source_link += '<small>Исключённые каналы в истории: '+escape(', '.join(row['excluded_sales_channels']))+'</small>'
            gap_attr='true' if row['price_gap'] and not row.get('goal_excluded_closed') else 'false';map_attr='true' if row['evidence']=='map_candidate' else 'false'
            attempt=row.get('last_attempt') or {}
            states={'offers':'получены цены','no_matches':'нет совпадений в прочитанной части каталога','unavailable':'каталог не прочитан','not_checked':'не прочитан в этом поиске','unmapped':'нет привязки каталога','prices_hidden':'цены не показаны','empty_catalog':'источник вернул пустой каталог; это не подтверждает отсутствие товаров','context_mismatch':'справочник или каталог не подтвердил адрес филиала','directory_not_listed':'филиал отсутствует в текущем справочнике сети','prices_unpublished':'в прочитанном источнике цены не опубликованы'}
            states['prices_unverified'] = 'выдача прочитана, цены кандидатов не подтверждены'
            if attempt.get('price_scope') == 'promotions':
                states.update(offers='получены опубликованные акции', no_matches='нет совпадений среди прочитанных акций',
                              unavailable='не удалось прочитать акции', empty_catalog='источник вернул пустую ленту акций')
            attempt_note=('<br>Последний поиск «'+escape(attempt.get('query') or '')+'»: '+escape(states.get(attempt.get('state'),'статус неизвестен'))+' · '+escape(attempt.get('observed_at') or '')) if attempt else ''
            for kind, sample in row['price_evidence_by_scope'].items():
                attempt_note += '<br>'+escape(PRICE_LABELS[kind])+' · '+escape(sample['observed_at'])
                if sample['validity'] == 'expired':
                    attempt_note += ' · опубликованный срок истёк'
            scan=row.get('last_promotion_scan')
            if scan:
                attempt_note += '<br><b>Лента акций: '+('прочитана целиком' if scan.get('complete') else 'прочитана часть')+'</b>'
                attempt_note += ' · строк '+str(scan.get('unique_rows',0))+' / '+str(scan.get('total_reported') if scan.get('total_reported') is not None else '?')
                attempt_note += ' · действующих цен '+str(scan.get('payable_offers',0))
                attempt_note += ' · будущих '+str(scan.get('future_rows',0))+' · '+escape(scan.get('observed_at',''))
                attempt_note += '<br>Только опубликованные акции без алкоголя; не полный ассортимент.'
            parts.append(f'<tr data-gap="{gap_attr}" data-map="{map_attr}"><td>{row["distance_m"]} м</td><td><a href="{url}" target="_blank" rel="noopener">{escape(row["address"] or "Адрес не указан")}</a>{source_link}</td><td>{escape(labels.get(row["evidence"],"Сведения требуют проверки"))}<small>{escape(row.get("catalog_scope") or "Объём каталога не подтверждён")}<br>{stamp}{stock_note}{attempt_note}</small></td></tr>')
        parts.append('</tbody></table></details>')
    stats=d['audit_progress']
    mandatory=d['mandatory_progress']
    if d['scope_exclusions']['sales_channels']:
        channels = ', '.join('Яндекс Еда' if channel == 'yandex_eda' else channel
                             for channel in d['scope_exclusions']['sales_channels'])
        parts.append('<p class="note">Исключённые каналы: '+escape(channels)+'. История сохранена отдельно от расчёта покрытия.</p>')
    if mandatory['closed_branches_excluded']:
        parts.insert(0, '<div class="note">По твоему выбору не учитываются '+str(mandatory['closed_branches_excluded'])+' закрытых по данным карты точек обязательных сетей. Исходные записи сохранены. Противоречащие друг другу статусы остаются на проверке; новые цены после сообщения о закрытии возвращают точку в расчёт.</div>')
    if mandatory['deferred_sources']:
        parts.insert(0, '<div class="note"><b>Обязательный список: '+str(mandatory['with_dated_price_examples'])+' из '+str(mandatory['known_branches'])+' филиалов с примерами цен ('+str(mandatory['price_example_percent'])+'%). Без цен: '+str(mandatory['without_price_examples'])+'.</b><p>Отложены по твоему выбору: '+escape(', '.join(mandatory['deferred_sources'].values()))+'. Это изменение списка задач, не новые подключения. Общий реестр сохранён; полный ассортимент не подтверждён.</p></div>')
    if d['excluded_store_records']:
        parts.append('<details><summary>Исключено по твоему выбору: '+str(stats['user_excluded_records'])+' точки</summary><ul>')
        for row in d['excluded_store_records']:
            parts.append('<li>'+escape(row.get('address') or 'Адрес не указан')+' · '+escape(row['exclusion_reason'])+'</li>')
        parts.append('</ul><p>Записи сохранены. Они не входят в цель подключения и не считаются подключёнными магазинами.</p></details>')
    progress_note = ('Общий реестр, включая отложенные сети: '+str(stats['unique_branches_with_dated_price_examples'])+' из '+str(stats['unique_known_branches'])+
        ' с датированными примерами цен ('+str(stats['unique_branch_price_example_percent'])+'%). В обязательном списке без примера цены прямого каталога — '+str(mandatory['without_branch_catalog_prices'])+' филиалов. '+
        'Исходный реестр сохранён: '+str(stats['points_with_dated_price_examples'])+' из '+str(stats['known_points'])+
        ' записей ('+str(stats['dated_price_example_percent'])+'%). Это история получения цен, не доля полного ассортимента и не проверка наличия сейчас. '+
        'Из '+str(stats['source_identity_records'])+' записей с идентификатором источника примеры есть у '+
        str(stats['source_identity_records_with_price_examples'])+'. Несопоставленные точки карты остаются в общем числе.')
    if stats['user_excluded_records']:
        progress_note += (' Ещё '+str(stats['user_excluded_records'])+' записи исключены по твоему выбору и сохранены отдельно; всего в реестре '+
            str(stats['inventory_records_including_user_exclusions'])+'. Исключения не являются новыми подключениями.')
    progress_note += (' Из засчитанных примеров '+str(stats['unique_price_examples_observed_within_24h'])+
        ' получены менее суток назад, '+str(stats['unique_price_examples_older_than_24h'])+
        ' — раньше. Даже недавний пример не гарантирует сегодняшнюю цену: при поиске требуется новый запрос.')
    progress_note += (' Подтверждённых дублей карты: '+str(stats['verified_duplicate_map_records'])+
        '; они не добавляют новые цены в счётчик. После исключения только этих дублей: '+
        str(stats['records_after_verified_map_deduplication'])+' записей, примеры цен у '+
        str(stats['price_example_percent_after_verified_map_deduplication'])+'%. Дополнительно сопоставлены дубли каналов: '+
        str(stats['verified_duplicate_channel_records'])+'. Остальные пробелы сохранены.')
    cards=''.join('<div><strong>'+str(value)+'</strong><span>'+label+'</span></div>' for value,label in [
        (mandatory['known_branches'],'филиалов в обязательной выборке'),
        (mandatory['with_dated_prices_by_scope']['branch_catalog'],'с примером цены прямого каталога'),
        (mandatory['with_branch_catalog_price_within_24h'],'с наблюдением прямой цены за 24 часа'),
        (mandatory['with_promotions_only'],'с примерами только из опубликованных акций')])
    queue=''.join('<li><b>'+escape(item['name'])+'</b> · без примера цены прямого каталога: '
        +str(item['without_branch_catalog_prices'])+'<p>'+escape(item['action'])+'</p></li>'
        for item in d['next_steps'] if item['without_branch_catalog_prices'])
    cards += '<p style="grid-column:1/-1">'+escape(progress_note)+'</p>'
    return '''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Охват магазинов · 3 км</title><style>
:root{color-scheme:dark;--background:#13201a;--panel:#1b2b23;--ink:#e5f1e9;--muted:#b0c2b6;--line:#405b49;--accent:#85dfae}
body{font:17px/1.5 system-ui;background:var(--background);color:var(--ink);max-width:1150px;margin:auto;padding:28px}h1{line-height:1.15}a{color:var(--accent)}
.note{padding:20px;background:#26352d;border-radius:16px}details{background:var(--panel);border:1px solid var(--line);border-radius:12px;margin:12px 0;padding:14px}
summary{cursor:pointer;display:flex;justify-content:space-between;gap:20px}summary span,small{color:var(--muted);font-size:14px}small{display:block}
table{width:100%;border-collapse:collapse}td,th{padding:12px 6px;border-top:1px solid var(--line);vertical-align:top;text-align:left}td:first-child{white-space:nowrap}td:nth-child(2){width:40%}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:20px 0}.stats div{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}.stats strong{display:block;font-size:30px}.stats span{font-size:14px}
.filters{display:flex;gap:12px;flex-wrap:wrap;margin:24px 0 8px}input,select{font:inherit;padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--panel);color:var(--ink)}input{flex:1;min-width:180px}li p{margin:4px 0 16px;color:var(--muted)}[hidden]{display:none!important}
@media(max-width:650px){body{padding:14px}summary{display:block}summary span{display:block}td,th{font-size:13px}.stats{grid-template-columns:repeat(2,1fr)}}
</style><a href="/">К поиску</a> · <a href="/api/coverage-signals">Сигналы по филиалам</a><h1>Покрытие магазинов в 3 км от дома</h1><p>Выбранная зона · расстояние по прямой</p><div class="note"><b>100% покрытия пока нет.</b><p>''' + escape(d['note']) + f'''</p><p>{d['point_count']} записей для сверки. Не подтверждённые дубли оставлены видимыми. Дата обновления реестра: {escape(d['generated_at'])}.</p></div><section class="stats">{cards}</section><p>Числа выше показывают историю проверок, а не свежесть цен. Пример цены не доказывает полный ассортимент или наличие на полке. Подтверждённого полного ассортимента всех филиалов пока нет ни у одной сети. Лавка, METRO, Буханка и канал Яндекс Еды исключены.</p><details><summary>Следующие пробелы: цены по филиалам</summary><ol>{queue}</ol></details><div class="filters"><input id="filterText" aria-label="Сеть или адрес" placeholder="Сеть или адрес"><select id="filterState" aria-label="Что показать"><option value="all">Все точки</option><option value="gap">Без примера цены</option><option value="map">Только точки карты для сверки</option><option value="priced">С датированным примером цены</option></select></div><p id="filterCount" role="status" aria-live="polite"></p>''' + ''.join(parts) + '''<script>
function filterCoverage(){
const query=document.querySelector('#filterText').value.trim().toLowerCase().replaceAll('ё','е'),state=document.querySelector('#filterState').value;let points=0,chains=0;
for(const chain of document.querySelectorAll('.chain')){let matches=0;
 for(const row of chain.querySelectorAll('tbody tr')){
  const text=(chain.dataset.name+' '+row.children[1].textContent).toLowerCase().replaceAll('ё','е');
  const visible=text.includes(query)&&(state==='all'||state==='gap'&&row.dataset.gap==='true'||state==='priced'&&row.dataset.gap==='false'||state==='map'&&row.dataset.map==='true');
  row.hidden=!visible;if(visible)matches++;
 }
 chain.hidden=!matches;if(matches){chains++;points+=matches;if(query||state!=='all')chain.open=true;}
}
document.querySelector('#filterCount').textContent='Показано записей: '+points+' · сетей: '+chains;
}
document.querySelector('#filterText').addEventListener('input',filterCoverage);document.querySelector('#filterState').addEventListener('change',filterCoverage);filterCoverage();
</script></html>'''
