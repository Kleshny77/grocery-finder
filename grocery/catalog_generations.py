"""Publish only consistent catalog generations and keep the last validated observations."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import sqlite3

from .deep_catalog import CATEGORY_SCOPE, branch_matches, encoded, price_matches_snapshot
from .coverage_signals import observe as observe_signal, tables as signal_tables
from .models import now


MIN_BASELINE_FOR_DROP_CHECK = 20
MIN_RETAINED_FRACTION = 0.60
STRUCTURAL_FAILURES = {
    'page_context_mismatch', 'store_context_mismatch', 'catalog_mode_mismatch', 'invalid_continuation',
    'invalid_total', 'catalog_total_changed', 'repeated_page', 'snapshot_changed_window',
    'snapshot_revision_changed', 'snapshot_repeated_sku', 'snapshot_invalid_window',
    'snapshot_boundary_changed', 'snapshot_boundary_missing',
    'snapshot_nonadjacent_cursor', 'incomplete_tail', 'catalog_schema_invalid', 'unversioned_continuation_expired',
    'category_context_mismatch', 'snapshot_category_head_mismatch',
}
DELTA_KINDS = {'upsert', 'removed', 'seasonal', 'unavailable', 'read_error', 'unknown'}


def scope_key(context):
    key = [context['source'],context['store']['id'],context['channel']]
    if context.get('scope')==CATEGORY_SCOPE:
        key += [CATEGORY_SCOPE,context['category']['id']]
    return encoded(key)


def checked_stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('catalog_observation_timezone_missing')
    return stamp


def scoped_row(context, row, observed_at, evidence):
    offer = row.get('offer') or {}
    return {
        'membership': 'present', 'state': 'unavailable' if row.get('availability') == 'unavailable' else 'observed',
        'name': row.get('name'), 'state_observed_at': observed_at, 'last_seen_at': observed_at,
        'state_evidence': evidence,
        'last_price': {
            'rub': offer['price_rub'], 'basis': offer.get('price_basis', 'package'),
            'observed_at': offer.get('observed_at') or observed_at, 'valid_until': offer.get('price_valid_until'),
            'requires_loyalty': offer.get('requires_loyalty', False), 'condition': offer.get('price_condition'),
            'quantity_promotion': offer.get('quantity_promotion'),
        } if price_matches_snapshot(row, context) else None,
    }


class CatalogGenerations:
    def __init__(self, snapshots):
        self.snapshots = snapshots
        self.path = snapshots.path
        with closing(sqlite3.connect(self.path)) as db, db:
            signal_tables(db)
            db.execute('''CREATE TABLE IF NOT EXISTS deep_catalog_heads(
                scope TEXT PRIMARY KEY, context TEXT NOT NULL, data TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS deep_catalog_rows(
                scope TEXT NOT NULL, sku TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(scope,sku))''')
            db.execute('''CREATE TABLE IF NOT EXISTS deep_catalog_changes(
                scope TEXT NOT NULL, change_id TEXT NOT NULL, fingerprint TEXT NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(scope,change_id))''')

    @staticmethod
    def _head(db, scope):
        row = db.execute('SELECT context,data FROM deep_catalog_heads WHERE scope=?', (scope,)).fetchone()
        return tuple(map(json.loads, row)) if row else (None, None)

    @staticmethod
    def _decision(db, ident):
        row = db.execute('SELECT data FROM deep_snapshot_decisions WHERE snapshot_id=?', (ident,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _write_head(db, scope, context, head):
        db.execute('INSERT OR REPLACE INTO deep_catalog_heads VALUES(?,?,?)', (scope, encoded(context), encoded(head)))

    def status(self, ident, sku=None):
        context = self.snapshots.context(ident)
        scope = scope_key(context)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN')
            decision = self._decision(db, ident)
            accepted_context, head = self._head(db, scope)
            matches = not accepted_context or branch_matches(accepted_context['store'], context['store'])
            result = {'snapshot_decision':decision, 'last_valid_generation':head if matches else None,
                      'last_valid_is_this_snapshot':bool(head and matches and head['generation_id'] == ident)}
            if sku is not None and head and matches:
                row = db.execute('SELECT data FROM deep_catalog_rows WHERE scope=? AND sku=?', (scope, sku)).fetchone()
                result['sku_in_last_valid_generation'] = json.loads(row[0]) if row else None
        return result

    def _assess_snapshot(self, context, manifest, previous_context, head, stop_reason):
        if stop_reason in STRUCTURAL_FAILURES:
            return 'quarantined', stop_reason
        if not manifest['reached_tail']:
            return 'collecting', 'incomplete_scan'
        if previous_context and not branch_matches(previous_context['store'], context['store']):
            return 'quarantined', 'branch_context_changed'
        if previous_context and previous_context['schema'] != context['schema']:
            return 'quarantined', 'source_schema_changed'
        if not manifest['published_catalog_complete']:
            reason = 'source_revision_missing' if not context['source_revision'] else 'snapshot_incomplete'
            return ('quarantined' if head else 'unverified'), reason
        if head:
            if checked_stamp(manifest['first_observed_at']) <= checked_stamp(head['observed_at']):
                return 'quarantined', 'snapshot_older_than_generation'
            if (head['unique_skus'] >= MIN_BASELINE_FOR_DROP_CHECK
                    and manifest['unique_skus'] < head['unique_skus'] * MIN_RETAINED_FRACTION):
                return 'quarantined', 'sku_count_dropped'
        return 'accepted', None

    def finish_snapshot(self, ident, stop_reason=None):
        context = self.snapshots.context(ident)
        scope = scope_key(context)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if decision := self._decision(db, ident):
                return decision
            manifest = self.snapshots.manifest(ident)
            previous_context, head = self._head(db, scope)
            status, reason = self._assess_snapshot(context, manifest, previous_context, head, stop_reason)
            result = {'status':status, 'reason':reason, 'decided_at':now(), 'observed_at':manifest['end'],
                      'candidate_skus':manifest['unique_skus'], 'last_valid_skus':head['unique_skus'] if head else None}
            if status == 'collecting':
                return result
            if status == 'accepted':
                self._publish_full(db, scope, context, manifest)
            # Compare unversioned terminal windows separately; they cannot establish a full catalog.
            category_listing = manifest.get('category_listing')
            incomplete_category = category_listing is not None and not category_listing['declared_count_matched']
            comparable = (status == 'accepted' or (status == 'unverified' and not manifest['source_limited']
                          and not manifest['duplicate_rows'] and manifest['reported_total'] is not None
                          and not incomplete_category))
            error = None
            if status == 'quarantined' and reason != 'snapshot_older_than_generation':
                error = reason
            elif status == 'unverified' and incomplete_category:
                error = 'category_listing_incomplete'
            if comparable or error:
                sample = manifest['unique_skus'] - manifest['price_states'].get('excluded_adult', 0)
                series = 'snapshot_versioned' if context['source_revision'] else 'snapshot_unversioned:' + encoded(context['sort'])
                if context['scope']==CATEGORY_SCOPE:
                    series += ':'+str(context['category']['id'])
                observe_signal(db, source=context['source'], store_id=context['store']['id'],
                    channel=context['channel'], scope=context['scope'], series=series,
                    observed_at=result['decided_at'] if error else manifest['end'],
                    count=manifest['unique_skus'] if comparable or error == 'sku_count_dropped' else None,
                    sample_count=sample if comparable else None,
                    unknown=sample-manifest['verified_priced_skus'] if comparable else None,
                    error=error, previous_count=head['unique_skus'] if head else None,
                    category_id=category_listing['id'] if category_listing else None)
            db.execute('INSERT INTO deep_snapshot_decisions VALUES(?,?)', (ident, encoded(result)))
            return result

    def _publish_full(self, db, scope, context, manifest):
        stamp = manifest['end']
        # Missing from a later accepted export is still not an explicit removal.
        db.execute("""UPDATE deep_catalog_rows SET data=json_set(data,'$.membership','unknown',
            '$.state','unknown','$.state_observed_at',?,'$.state_evidence','not_in_complete_snapshot') WHERE scope=? AND json_extract(data,'$.membership')='present'""",
            (stamp, scope))
        for page in self.snapshots.pages(manifest['id']):
            db.executemany('INSERT OR REPLACE INTO deep_catalog_rows VALUES(?,?,?)', [
                (scope, row['sku'], encoded(scoped_row(context, row, page['observed_at'], 'full_snapshot'))) for row in page['rows']])
        head = {'revision':context['source_revision'], 'generation_id':manifest['id'],
                'baseline_snapshot_id':manifest['id'], 'observed_at':stamp, 'unique_skus':manifest['unique_skus'],
                'needs_reconciliation':False}
        self._write_head(db, scope, context, head)

    def apply_delta(self, context, *, change_id, base_revision, revision, observed_at, changes, reported_total=None):
        """Apply changes from an adapter that verified the retailer's revision and exact branch."""
        stamp = checked_stamp(observed_at)
        if (context.get('scope') != 'published_catalog' or not change_id or not base_revision or not revision
                or base_revision == revision or not isinstance(changes, list)
                or (reported_total is not None and (type(reported_total) is not int or reported_total < 0))):
            raise ValueError('invalid_catalog_delta')
        seen = set()
        for change in changes:
            if not isinstance(change, dict):
                raise ValueError('invalid_catalog_delta_change')
            sku, kind, row = change.get('sku'), change.get('kind'), change.get('row')
            if (not isinstance(sku, str) or not sku or sku in seen or not isinstance(kind, str) or kind not in DELTA_KINDS
                    or (kind == 'upsert' and (not isinstance(row, dict) or row.get('sku') != sku
                                            or not isinstance(row.get('price_state'), str)))):
                raise ValueError('invalid_catalog_delta_change')
            seen.add(sku)
        changes = sorted(changes, key=lambda change: change['sku'])
        scope = scope_key(context)
        fingerprint = hashlib.sha256(encoded([context, base_revision, revision, observed_at, reported_total, changes]).encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT fingerprint,data FROM deep_catalog_changes WHERE scope=? AND change_id=?',
                                  (scope, change_id)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise ValueError('catalog_delta_id_reused')
                return json.loads(previous[1])
            accepted_context, head = self._head(db, scope)
            if not head:
                reason = 'missing_baseline'
            elif not branch_matches(accepted_context['store'], context['store']):
                reason = 'branch_context_changed'
            elif accepted_context['schema'] != context['schema']:
                reason = 'source_schema_changed'
            elif head['needs_reconciliation'] or head['revision'] != base_revision:
                reason = 'revision_gap'
            elif stamp < checked_stamp(head['observed_at']):
                reason = 'delta_older_than_generation'
            else:
                reason = None
            if not reason:
                db.execute('SAVEPOINT apply_delta_rows')
                count = head['unique_skus']
                for change in changes:
                    count += self._apply_change(db, scope, accepted_context, observed_at, change)
                if reported_total is not None and count != reported_total:
                    db.execute('ROLLBACK TO apply_delta_rows')
                    reason = 'delta_total_mismatch'
                db.execute('RELEASE apply_delta_rows')
            if reason:
                if head and reason in {'revision_gap', 'delta_total_mismatch'}:
                    head['needs_reconciliation'] = True
                    self._write_head(db, scope, accepted_context, head)
                state = 'quarantined' if reason in {'branch_context_changed','source_schema_changed','delta_older_than_generation'} else 'reconcile_required'
                result = {'status':state, 'reason':reason, 'observed_at':observed_at}
            else:
                head.update(revision=revision, generation_id=change_id, observed_at=observed_at, unique_skus=count)
                self._write_head(db, scope, accepted_context, head)
                result = {'status':'accepted','reason':None,'observed_at':observed_at,'revision':revision,'unique_skus':count}
            db.execute('INSERT INTO deep_catalog_changes VALUES(?,?,?,?)', (scope, change_id, fingerprint, encoded(result)))
            return result

    @staticmethod
    def _apply_change(db, scope, context, stamp, change):
        sku, kind = change['sku'], change['kind']
        prior = db.execute('SELECT data FROM deep_catalog_rows WHERE scope=? AND sku=?', (scope, sku)).fetchone()
        value = json.loads(prior[0]) if prior else {'membership':'unknown','last_seen_at':None,'last_price':None,'name':None}
        was_present = value['membership'] == 'present'
        if kind == 'upsert':
            value = scoped_row(context, change['row'], stamp, 'native_delta')
        elif kind == 'removed':
            value.update(membership='removed', state=kind, state_observed_at=stamp, state_evidence='native_delta')
        elif value['membership'] != 'removed':
            value.update(state=kind, state_observed_at=stamp, state_evidence='native_delta')
        db.execute('INSERT OR REPLACE INTO deep_catalog_rows VALUES(?,?,?)', (scope, sku, encoded(value)))
        return int(value['membership'] == 'present') - int(was_present)
