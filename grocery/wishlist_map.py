"""Read-only map of reviewed report branches versus the known coverage inventory."""
import math
from collections import defaultdict
from datetime import datetime, timezone
from .coverage import branch_groups
from .coverage_scope import PRICE_LABELS
from .models import now
from .offer_state import evidence_age, fresh_observation
from .zones import ZONES


def banner(source, branch_name, chain_name):
    """Show the retail banner, without internal branch numbers in native names."""
    if source == 'magnit':
        for label in ('Заряд от Магнита', 'М.Косметик', 'Моя цена', 'Магнит Опт', 'В1 · группа Магнит'):
            if (branch_name or '').startswith(label):
                return label
    if source == 'auchan' and (branch_name or '').upper().startswith('АТАК'):
        return 'Атак'
    if source == 'yarche':
        return 'Ярче!'
    return chain_name


def latest_scoped_prices(rows, clock):
    latest, ages = {}, {}
    for row in rows:
        scoped = row.get('price_evidence_by_scope')
        if not isinstance(scoped, dict):
            continue
        for scope, sample in scoped.items():
            if scope not in PRICE_LABELS or not isinstance(sample, dict):
                continue
            stamp = sample.get('observed_at')
            age = evidence_age(stamp, as_of=clock)
            if age is None or age < 0 or age >= ages.get(scope, math.inf):
                continue
            ages[scope] = age
            latest[scope] = {'observed_at':stamp, 'sales_channel':sample.get('sales_channel'),
                             'validity':sample.get('validity', 'unknown'), 'within_24h':age <= 86400}
    return latest


def store_map(view, inventory, *, depths=(), field_states=None):
    names = {c['source']: c['name'] for c in inventory['chains']}
    policies = {c['source']: c.get('policy') or {} for c in inventory['chains']}
    records = {(r['source'], str(r['id'])): r for r in inventory['stores']}
    deferred = inventory.get('mandatory_progress', {}).get('deferred_sources', {})
    inactive = inventory.get('scope_exclusions', {}).get('inactive_sources', {})

    groups = branch_groups([r if not r.get('canonical_store_id') or r.get('verified_identity') else
                            {**r, 'canonical_store_id':None} for r in records.values()])
    canonical = {(r['source'], str(r['id'])): key for key, rows in groups.items() for r in rows}
    depth_by_branch = defaultdict(list)
    for row in depths:
        key = (row['source'], str(row['store']['id']))
        depth_by_branch[canonical.get(key, key)].append(row)
    field_by_branch = {}
    for state in (field_states or {}).values():
        report = state.get('last_report') or {}
        if report.get('kind') not in {'found','checkout_match','checkout_mismatch'}:
            continue
        source,channel,store_id,_ = report['identity']
        key = (source, str(store_id))
        key = canonical.get(key, key)
        stamp = datetime.fromisoformat(report.get('occurred_at') or report['reported_at'])
        if key not in field_by_branch or stamp > field_by_branch[key][0]:
            field_by_branch[key] = (stamp, report['kind'])
    exclusions = {(r['source'],str(r['store_id'])):r['observation']
                  for r in inventory.get('mandatory_progress', {}).get('closed_exclusions',[])}
    clock = datetime.now(timezone.utc)
    stores = {}
    for key, rows in groups.items():
        root = records.get(key, rows[0])
        closed = any(r.get('goal_excluded_closed') for r in rows)
        policy_scope = (inactive.get(key[0]) or policies.get(key[0], {}).get('coverage_scope')
                        or (root.get('policy') or {}).get('coverage_scope'))
        priced = [r for r in rows if r.get('has_dated_price_example')]
        latest_price = max(priced, key=lambda r:datetime.fromisoformat(r['observed_at']), default={})
        attempts = [r['last_attempt'] for r in rows if (r.get('last_attempt') or {}).get('observed_at')]
        latest_attempt = max(attempts, key=lambda a:a['observed_at'], default={})
        scopes = sorted({r['catalog_scope'] for r in priced if r.get('catalog_scope')})
        hint = root.get('unverified_location_hint')
        address = root.get('resolved_address') or root.get('address')
        if not address or address == 'Адрес не указан в OSM':
            address = 'Ориентир · ' + hint['address_hint'] if hint else 'Адрес требует уточнения'
        stores[key] = dict(
            key='|'.join(key), source=key[0], id=key[1],
            name=banner(key[0], root.get('name'), names.get(key[0], key[0])),
            chain_name=names.get(key[0], key[0]),
            address=address, unverified_location_hint=hint,
            latitude=root.get('latitude'), longitude=root.get('longitude'), distance_m=root.get('distance_m'),
            in_registry=True, required=key[0] not in deferred and not closed and policy_scope not in {'closed','redirected'},
            closed=closed, deferred=key[0] in deferred, has_price_example=bool(priced),
            closure=exclusions.get(key), identity_status=root.get('identity_status'), policy_scope=policy_scope,
            directory_url=root.get('url'),
            aliases=[{'id':str(r['id']), 'address':r.get('address'), 'proof':r.get('verified_identity')}
                     for r in rows if str(r['id']) != key[1]],
            price_example_at=latest_price.get('observed_at'),
            price_evidence_by_scope=latest_scoped_prices(rows, clock),
            last_attempt=latest_attempt, catalog_scopes=scopes,
            price_example=latest_price.get('last_price_example'),
            reviewed=0, wishlist=0, archive=0, pending=0, products=[], reports=set())

    missing_coordinates = 0
    for row in view['items']:
        # The report's original store is the one the user saw. A later refresh
        # must not silently move that history to another branch.
        offer = row['original']
        store = offer.get('store') or {}
        if not offer.get('source') or not store.get('id'):
            missing_coordinates += 1
            continue
        key = offer['source'], str(store['id'])
        key = canonical.get(key, key)
        if key not in stores:
            stores[key] = dict(
                key='|'.join(key), source=key[0], id=key[1], name=names.get(key[0], store.get('name') or key[0]),
                address=store.get('address') or 'Адрес требует уточнения',
                latitude=store.get('latitude'), longitude=store.get('longitude'), distance_m=store.get('distance_m'),
                in_registry=False, required=False, closed=False, deferred=key[0] in deferred,
                has_price_example=False, price_example_at=None, price_evidence_by_scope={},
                last_attempt={}, catalog_scopes=[], price_example=None,
                reviewed=0, wishlist=0, archive=0, pending=0, products=[], reports=set())
        entry = stores[key]
        status = row['disposition']
        if status not in {'wishlist', 'archive', 'pending'}:
            continue
        entry[status] += 1
        entry['reports'].add(row['report_id'])
        if status != 'pending':
            entry['reviewed'] += 1
            entry['products'].append({'name':offer['name'], 'disposition':status, 'report_id':row['report_id']})
        if entry['latitude'] is None or entry['longitude'] is None:
            entry['latitude'], entry['longitude'] = store.get('latitude'), store.get('longitude')

    points, unmapped = [], []
    for key, entry in stores.items():
        entry['catalog_progress'] = sorted(depth_by_branch[key], key=lambda r:r['last_attempt_at'], reverse=True)
        catalog_passes = [r for r in entry['catalog_progress'] if r['scope']=='published_catalog' and r['complete'] and r['fresh']]
        stamp = entry['price_example_at']
        field = field_by_branch.get(key)
        entry.update(price_within_24h=fresh_observation(stamp, max_age=86400, as_of=clock),
                     completed_catalog_pass=bool(catalog_passes),
                     field_confirmation={'observed_at':field[0].isoformat(), 'kind':field[1]} if field else None)
        entry['reports'] = sorted(entry['reports'])
        if not all(isinstance(entry.get(k), (int, float)) and math.isfinite(entry[k]) for k in ('latitude','longitude')):
            missing_coordinates += entry['reviewed'] + entry['pending']
            unmapped.append(entry)
            continue
        points.append(entry)
    points.sort(key=lambda r: (r['distance_m'] if r['distance_m'] is not None else math.inf, r['source'], r['id']))
    for i, entry in enumerate(points, 1):
        entry['number'] = i

    by_chain = []
    all_stores = points + unmapped
    for source in sorted({r['source'] for r in all_stores}, key=lambda s:names.get(s,s)):
        own = [r for r in all_stores if r['source'] == source]
        required = [r for r in own if r['required']]
        by_chain.append(dict(source=source, name=names.get(source, own[0]['name']),
            reviewed=sum(r['reviewed'] > 0 for r in own), wishlist=sum(r['wishlist'] > 0 for r in own),
            required=len(required), with_price_examples=sum(r['has_price_example'] for r in required),
            with_recent_prices=sum(r['price_within_24h'] for r in required),
            with_completed_catalog=sum(r['completed_catalog_pass'] for r in required),
            with_field_confirmation=sum(r['field_confirmation'] is not None for r in required),
            unshown=sum(r['reviewed'] == 0 for r in required)))
    required = [r for r in all_stores if r['required']]
    return dict(generated_at=now(), inventory_at=inventory.get('generated_at'), home=ZONES['home'], stores=points,
        unmapped_stores=unmapped, chains=by_chain,
        price_scope_labels=PRICE_LABELS, full_assortment_verified=False,
        counts={**view['counts'], 'reviewed_products':sum(r['reviewed'] for r in points),
            'reviewed_stores':sum(r['reviewed'] > 0 for r in points),
            'wishlist_stores':sum(r['wishlist'] > 0 for r in points),
            'known_registry_branches':len(groups),
            'required_stores':len(required),
            'required_with_prices':sum(r['has_price_example'] for r in required),
            'required_with_recent_prices':sum(r['price_within_24h'] for r in required),
            'required_with_completed_catalog':sum(r['completed_catalog_pass'] for r in required),
            'required_with_field_confirmation':sum(r['field_confirmation'] is not None for r in required),
            'required_unshown':sum(not r['reviewed'] for r in required),
            'required_without_prices':sum(not r['has_price_example'] for r in required),
            'closed_excluded':inventory.get('mandatory_progress',{}).get('closed_branches_excluded',0),
            'unmapped_products':missing_coordinates},
        note='Были в подборках = сохранён выбор по строкам этих филиалов. Это не все опрошенные магазины. '
             'Пример цены имеет свою дату и не подтверждает полный ассортимент. Карта не запускает поиск цен.')
