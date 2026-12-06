"""Published Magnit category coverage for an observed store menu."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from .catalog_category_fields import listing_variant
from .coverage_signals import stamp
from .deep_catalog import (CATEGORY_SCOPE, CatalogSnapshots, branch_matches, checked_category, encoded,
                           snapshot_listing_manifest)
from .magnit_variant_coverage import variant_coverage
from .normalize import assorted_product, clean


SOURCE = 'magnit'
CHANNEL = 'magnit_in_store'
MENU_SCOPE = 'published_category_tree'
PRICE_OPTION_FIELDS = ('fresh_comparable_prices', 'fresh_quantity_quotes', 'without_fresh_price')


def complete_listing(snapshot):
    snapshot = snapshot or {}
    listing = snapshot.get('category_listing') or {}
    decision = snapshot.get('snapshot_decision') or {}
    return (decision.get('status') != 'quarantined' and listing.get('declared_count_matched') is True
            and listing.get('head_variants_rechecked') is True)


def age_filtered_listing(snapshot):
    snapshot = snapshot or {}
    listing = snapshot.get('category_listing') or {}
    decision = snapshot.get('snapshot_decision') or {}
    count = listing.get('excluded_adult_skus', 0)
    return (decision.get('status') != 'quarantined' and count > 0 and count == listing.get('observed_unique_skus')
            and listing.get('declared_count_matched') is True
            and listing.get('head_variants_rechecked') is False)


def validated_tree(nodes):
    if not isinstance(nodes, list) or not nodes:
        raise ValueError('catalog_tree_invalid')
    categories = [checked_category(node) for node in nodes]
    by_id = {node['id']: node for node in categories}
    if len(categories) != len(by_id) or any('child_ids' not in node for node in categories):
        raise ValueError('catalog_tree_invalid')

    children = defaultdict(list)
    for node in categories:
        path = node['path']
        if len(path) == 1:
            continue
        parent = by_id.get(path[-2]['id'])
        if parent is None or parent['path'] != path[:-1]:
            raise ValueError('catalog_tree_invalid')
        children[parent['id']].append(node['id'])
    if any(node['child_ids'] != sorted(children[node['id']]) for node in categories):
        raise ValueError('catalog_tree_invalid')
    return sorted(categories, key=lambda node: node['id'])


def record_menu(snapshots, store, store_type, nodes, observed_at):
    """Keep the latest addressed tree and start a new window when it changes."""
    observed = stamp(observed_at)
    if (observed is None or not branch_matches(store, store)
            or not re.fullmatch(r'[0-9]{1,14}', str(store['id']))
            or not isinstance(store_type, str) or not re.fullmatch(r'[1-9][0-9]?', store_type)):
        raise ValueError('catalog_tree_context_unverified')
    categories = validated_tree(nodes)
    payload = encoded({'store_type': store_type, 'nodes': categories})
    digest = hashlib.sha256(payload.encode()).hexdigest()
    branch = {key: store[key] for key in ('id', 'address', 'latitude', 'longitude')}
    branch['id'] = str(branch['id'])
    if isinstance(store.get('name'), str) and store['name']:
        branch['name'] = store['name']
    identity = branch['id'], CHANNEL
    observation_time = observed.isoformat()
    with closing(snapshots.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS deep_magnit_menus(
            store_id TEXT NOT NULL, channel TEXT NOT NULL, store TEXT NOT NULL,
            menu TEXT NOT NULL, menu_sha256 TEXT NOT NULL,
            first_observed_at TEXT NOT NULL, last_observed_at TEXT NOT NULL,
            PRIMARY KEY(store_id, channel))''')
        previous = db.execute('''SELECT store,menu_sha256,first_observed_at,last_observed_at,menu
            FROM deep_magnit_menus WHERE store_id=? AND channel=?''', identity).fetchone()
        is_same_menu = previous and digest == previous[1] and branch_matches(branch, json.loads(previous[0]))
        if previous is not None and observed <= stamp(previous[3]):
            prior_first = stamp(previous[2])
            if is_same_menu and observed >= prior_first:
                return digest, previous[2]
            if not is_same_menu and observed >= prior_first and previous[2] != previous[3]:
                # The latest menu remains current, but an intervening different
                # menu disproves continuity between its earlier observations.
                db.execute('''UPDATE deep_magnit_menus SET first_observed_at=last_observed_at
                    WHERE store_id=? AND channel=?''', identity)
            return digest, observation_time
        if is_same_menu:
            db.execute('''UPDATE deep_magnit_menus SET store=?,last_observed_at=?
                WHERE store_id=? AND channel=?''', (encoded(branch), observation_time, *identity))
            return digest, previous[2]
        if previous is not None:
            db.execute('''CREATE TABLE IF NOT EXISTS deep_magnit_previous_menus(
                store_id TEXT NOT NULL, channel TEXT NOT NULL, store TEXT NOT NULL,
                menu_sha256 TEXT NOT NULL, first_observed_at TEXT NOT NULL,
                last_observed_at TEXT NOT NULL, menu TEXT NOT NULL, PRIMARY KEY(store_id, channel))''')
            db.execute('INSERT OR REPLACE INTO deep_magnit_previous_menus VALUES(?,?,?,?,?,?,?)',
                       (*identity, *previous))
        db.execute('''INSERT INTO deep_magnit_menus VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(store_id,channel) DO UPDATE SET store=excluded.store,menu=excluded.menu,
            menu_sha256=excluded.menu_sha256,first_observed_at=excluded.first_observed_at,
            last_observed_at=excluded.last_observed_at''',
            (*identity, encoded(branch), payload, digest, observation_time, observation_time))
    return digest, observation_time


class _ReportConnection:
    """Let snapshot methods borrow one pinned read transaction."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, *args):
        return self.connection.execute(*args)

    def close(self):
        pass


class _ReportSnapshots(CatalogSnapshots):
    def __init__(self, path, connection):
        super().__init__(path, read_only=True)
        self._connection = _ReportConnection(connection)

    def connect(self):
        return self._connection


def latest_observations(db, store, digest, first_observed_at, nodes, *, sort=None, strict_epoch=False,
                        include_failed_heads=False, exclude_quarantined=False, before=None):
    # A rejected first window is useful for scheduling only. It adds no rows to coverage.
    page_proof = '''(p.snapshot_id IS NOT NULL OR EXISTS (SELECT 1 FROM deep_snapshot_decisions d
        WHERE d.snapshot_id=s.id AND json_extract(d.data,'$.status')='quarantined'))''' if include_failed_heads else 'p.snapshot_id IS NOT NULL'
    if exclude_quarantined and db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_snapshot_decisions'").fetchone():
        page_proof += ''' AND NOT EXISTS (SELECT 1 FROM deep_snapshot_decisions d
            WHERE d.snapshot_id=s.id AND json_extract(d.data,'$.status')='quarantined')'''
    candidates = db.execute(f'''SELECT s.id,s.context,s.started_at,
        json_group_array(p.recorded_at) FILTER (WHERE p.snapshot_id IS NOT NULL)
        FROM deep_snapshots s LEFT JOIN deep_pages p ON p.snapshot_id=s.id
        WHERE json_extract(s.context,'$.source')=?
        AND json_extract(s.context,'$.channel')=?
        AND json_extract(s.context,'$.scope')=?
        AND CAST(json_extract(s.context,'$.store.id') AS TEXT)=?
        AND json_extract(s.context,'$.menu_sha256')=?
        AND json_extract(s.context,'$.category.id') IN (SELECT value FROM json_each(?))
        AND {page_proof}
        GROUP BY s.id''', (SOURCE, CHANNEL, CATEGORY_SCOPE, str(store['id']), digest, encoded(list(nodes))))
    selected = {}
    for ident, raw_context, started_at, times in candidates:
        context = json.loads(raw_context)
        category = context.get('category') or {}
        category_id = category.get('id')
        if (category != nodes.get(category_id) or not branch_matches(store, context.get('store'))
                or sort is not None and context['sort'] != sort):
            continue
        start = stamp(started_at)
        menu_time = stamp(context.get('menu_observed_at', started_at))
        menu_first = context.get('menu_first_observed_at')
        if start is None or menu_time is None or not first_observed_at <= menu_time <= start:
            continue
        if (strict_epoch or menu_first is not None) and stamp(menu_first) != first_observed_at:
            continue
        page_times = [stamp(value) for value in json.loads(times)]
        if any(value is None or value < start for value in page_times):
            continue
        observed = max(page_times, default=start), start, ident
        if before is not None and observed[0] >= before:
            continue
        if category_id not in selected or observed > selected[category_id]:
            selected[category_id] = observed
    return {category: observation[2] for category, observation in selected.items()}


def observed_category(node, manifest):
    if manifest is None:
        return node | {'state': 'not_read', 'snapshot_id': None, 'source_expected_count': None,
                       'observed_unique_skus': 0, 'excluded_adult_skus': None, 'field_coverage': None, 'freshness': None,
                       'manufacturer_unspecified_skus': None,
                       'conditional_price_coverage': None, 'quantity_prices_unknown_loyalty': None,
                       'price_options': None, 'exact_photo_evidence': None}
    category = manifest['category_listing']
    complete = category['declared_count_matched'] and category['head_variants_rechecked']
    conditional = manifest['conditional_price_coverage']
    comparable_count = manifest['freshness']['price']['fresh']
    quantity_count = conditional['confirmed']
    return node | {
        'state': 'declared_count_matched' if complete else 'partial',
        'snapshot_id': manifest['id'], 'source_expected_count': manifest['reported_total'],
        'observed_unique_skus': manifest['unique_skus'], 'first_observed_at': manifest['first_observed_at'],
        'last_observed_at': manifest['end'], 'source_revision': manifest['source_revision'],
        'excluded_adult_skus': category.get('excluded_adult_skus', 0),
        **({'listing_gap': 'variants_excluded_by_age_filter'} if age_filtered_listing(manifest) else {}),
        'field_coverage': manifest['field_coverage'], 'nutrition_evidence': manifest['nutrition_evidence'],
        'exact_photo_evidence': manifest['exact_photo_evidence'],
        'manufacturer_unspecified_skus': manifest['manufacturer_unspecified_skus'],
        'conditional_price_coverage': conditional,
        'quantity_prices_unknown_loyalty': manifest['quantity_prices_unknown_loyalty'],
        'price_options': {
            'fresh_comparable_prices': comparable_count, 'fresh_quantity_quotes': quantity_count,
            'without_fresh_price': manifest['unique_skus'] - comparable_count - quantity_count,
        },
        'freshness': manifest['freshness'], 'next_unread_offset': manifest['next_unread_offset'],
    }


def missing_fields(categories):
    observed_rows = 0
    missing = dict.fromkeys(('price', 'availability', 'exact_name', 'working_photo', 'nutrition'), 0)
    for node in categories:
        fields = node['field_coverage']
        if fields is None:
            continue
        observed_rows += node['observed_unique_skus']
        for field in missing:
            count = node['nutrition_evidence'] if field == 'nutrition' else fields[field]
            missing[field] += count['total'] - count['confirmed']
    return {'scope': 'category_observations', 'observed_rows': observed_rows, 'missing': missing}


def stored_menu(db, store_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_magnit_menus'").fetchone():
        return None
    row = db.execute('''SELECT store,menu,menu_sha256,first_observed_at,last_observed_at
        FROM deep_magnit_menus WHERE store_id=? AND channel=?''', (str(store_id), CHANNEL)).fetchone()
    if row is None:
        return None
    raw_store, raw_menu, digest, first, last = row
    return json.loads(raw_store), json.loads(raw_menu), digest, first, last


def menu_coverage(reader, db, store_id, clock):
    stored = stored_menu(db, store_id)
    if stored is None:
        return None
    store, menu, digest, first, last = stored
    nodes = {node['id']: node for node in menu['nodes']}
    selected = latest_observations(db, store, digest, stamp(first), nodes, exclude_quarantined=True)
    observed = []
    memberships = defaultdict(set)
    variants = set()
    observations = defaultdict(list)
    listing_names = defaultdict(set)
    unknown_variants = set()
    for category_id, node in nodes.items():
        ident = selected.get(category_id)
        witnesses = {}
        manifest = reader.manifest(ident, clock=clock, variant_witnesses=witnesses) if ident else None
        observed.append(observed_category(node, manifest))
        if ident is None:
            continue
        for page in reader.pages(ident):
            for listing in page['rows']:
                sku = listing['sku']
                memberships[sku].add(category_id)
                name = clean(listing.get('name')).casefold()
                if name and not assorted_product(name) and listing['price_state'] != 'excluded_adult':
                    listing_names[sku].add(name)
                if variant := listing_variant(listing):
                    variants.add(variant)
                else:
                    unknown_variants.add(sku)
        for witness in witnesses.values():
            if variant := listing_variant(witness['row']):
                observations[variant].append(witness)
    unresolved = {variant for variant, witnesses in observations.items()
                  if any(witness.get('variant_unresolved') for witness in witnesses)}
    variants.difference_update(unresolved)
    unknown_variants.update(variant[0] for variant in unresolved)
    counts = Counter(node['state'] for node in observed)
    price_options = Counter()
    for node in observed:
        if node['price_options'] is not None:
            price_options.update(node['price_options'])
    return {
        'source': SOURCE, 'store_id': store['id'], 'store': store, 'store_type': menu['store_type'],
        'channel': CHANNEL, 'scope': MENU_SCOPE, 'menu_sha256': digest,
        'listing_filters': {'include_adult_goods': False},
        'menu_first_observed_at': first, 'menu_observed_at': last,
        'category_counts': {'total': len(nodes), 'read': len(selected),
                            **{state: counts[state] for state in ('declared_count_matched', 'partial', 'not_read')}},
        'categories': observed,
        'observed_unique_skus': len(memberships),
        'observed_unique_variants': len(variants),
        'overlapping_category_skus': sum(len(categories) > 1 for categories in memberships.values()),
        'conflicting_variant_skus': sum(len(keys) > 1 for keys in listing_names.values()),
        'unknown_variant_skus': len(unknown_variants),
        'category_field_unknowns': missing_fields(observed),
        'category_price_options': {'scope': 'category_observations',
                                   **{field: price_options[field] for field in PRICE_OPTION_FIELDS}},
        'variant_coverage': variant_coverage(variants, observations, clock),
        'independent_assortment_total': None,
        'full_assortment_verified': False,
        'physical_shelf_verified': False,
    }


def tree_progress(snapshots, store_id):
    """Report one menu and its category witnesses from a consistent read-only view."""
    path = Path(snapshots.path)
    if not path.is_file():
        return None
    ledger = CatalogSnapshots(path, read_only=True)
    clock = datetime.now(timezone.utc)
    with closing(ledger.connect()) as db, db:
        db.execute('BEGIN')
        return menu_coverage(_ReportSnapshots(path, db), db, str(store_id), clock)


def _checkpoint(reader, ident, decision):
    context = reader.context(ident)
    pages = reader.pages(ident)
    listing, _, _ = snapshot_listing_manifest(context, pages)
    observed_times = [page['observed_at'] for page in pages]
    return {
        'id': ident, 'start': context['started_at'], 'sort': context['sort'],
        'source_revision': context['source_revision'],
        'first_observed_at': min(observed_times, key=stamp, default=None),
        'end': max(observed_times, key=stamp, default=None),
        'snapshot_decision': decision,
        **{key:listing[key] for key in ('reported_total','unique_skus','reached_tail','next_unread_offset',
                                        'source_limited','category_listing')},
        'menu_sha256': context['menu_sha256'], 'menu_observed_at': context['menu_observed_at'],
        'menu_first_observed_at': context['menu_first_observed_at'],
    }


def batch_checkpoints(snapshots, store, categories, menu, *, include_failed_heads=False):
    """Find checkpoint cursors for the exact menu epoch without reading product fields."""
    path = Path(snapshots.path)
    if not path.is_file():
        raise ValueError('catalog_tree_changed')
    with closing(CatalogSnapshots(path, read_only=True).connect()) as db, db:
        db.execute('BEGIN')
        saved = stored_menu(db, store['id'])
        if saved is None:
            raise ValueError('catalog_tree_changed')
        branch, current, digest, first, last = saved
        epoch = stamp(first)
        observation = stamp(menu.get('menu_observed_at', first))
        nodes = {node['id']: node for node in current['nodes']}
        if (not branch_matches(branch, store) or menu.get('menu_sha256') != digest
                or stamp(menu.get('menu_first_observed_at')) != epoch or observation is None
                or not epoch <= observation <= stamp(last)
                or any(nodes.get(key) != node for key, node in categories.items())):
            raise ValueError('catalog_tree_changed')
        decisions = db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_snapshot_decisions'").fetchone()
        selected = latest_observations(db, branch, digest, epoch, categories, sort=menu.get('sort'), strict_epoch=True,
                                       include_failed_heads=include_failed_heads and bool(decisions))
        reader = _ReportSnapshots(path, db)
        checkpoints = {}
        for category_id, ident in selected.items():
            saved_decision = (db.execute('SELECT data FROM deep_snapshot_decisions WHERE snapshot_id=?',
                                         (ident,)).fetchone() if decisions else None)
            checkpoints[category_id] = _checkpoint(reader, ident, json.loads(saved_decision[0]) if saved_decision else None)
        return checkpoints


def previous_category_checkpoints(snapshots, store, categories, menu):
    """Hint which unchanged sections to reread. Historical windows cannot be resumed."""
    if not categories:
        return {}
    path = Path(snapshots.path)
    ledger = CatalogSnapshots(path, read_only=True)
    with closing(ledger.connect()) as db, db:
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_magnit_previous_menus'").fetchone():
            return {}
        current = stored_menu(db, store['id'])
        if current is None or (current[2], current[3]) != (menu['menu_sha256'], menu['menu_first_observed_at']):
            raise ValueError('catalog_tree_changed')
        previous = db.execute('''SELECT store,menu_sha256,first_observed_at,last_observed_at,menu
            FROM deep_magnit_previous_menus WHERE store_id=? AND channel=?''', (str(store['id']), CHANNEL)).fetchone()
        if previous is None:
            return {}
        raw_branch, digest, first, last, raw_tree = previous
        tree = json.loads(raw_tree)
        epoch = stamp(current[3])
        if (stamp(last) >= epoch or tree['store_type'] != current[1]['store_type']
                or not branch_matches(store, json.loads(raw_branch))):
            return {}
        unchanged = {node['id']:node for node in tree['nodes'] if categories.get(node['id']) == node}
        if not unchanged:
            return {}
        selected = latest_observations(db, store, digest, stamp(first), unchanged, strict_epoch=True, before=epoch)
        reader = _ReportSnapshots(path, db)
        completed = {}
        for category_id, ident in selected.items():
            decision = db.execute('SELECT data FROM deep_snapshot_decisions WHERE snapshot_id=?', (ident,)).fetchone()
            checkpoint = _checkpoint(reader, ident, json.loads(decision[0]) if decision else None)
            if complete_listing(checkpoint):
                completed[category_id] = ident
        return completed
