"""Compare saved catalog snapshots before claiming a branch release."""
import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sys

from grocery.deep_acceptance import PROVEN_PRODUCT_FIELDS, proven_product_fields, validate_manifest
from grocery.deep_catalog import CatalogSnapshots, branch_matches


DEPTH_COUNTS = ('unique_skus', 'verified_priced_skus', 'availability_observed_skus', 'nutrition_observed_skus')


def saved_decision(snapshots, ident):
    with closing(snapshots.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_snapshot_decisions'").fetchone():
            return None
        row = db.execute('SELECT data FROM deep_snapshot_decisions WHERE snapshot_id=?', (ident,)).fetchone()
        return json.loads(row[0]) if row else None


def compare_release(baseline, baseline_id, candidate, candidate_id, controls):
    if not controls:
        raise ValueError('control_skus_required')
    old_context = baseline.context(baseline_id)
    new_context = candidate.context(candidate_id)
    if (any(old_context[k] != new_context[k] for k in ('source', 'channel', 'scope'))
            or not branch_matches(old_context['store'], new_context['store'])):
        return {'status': 'blocked', 'issues': [{'reason': 'catalog_context_changed'}]}
    if old_context['schema'] != new_context['schema']:
        return {'status': 'blocked', 'issues': [{'reason': 'catalog_schema_changed'}]}

    issues = []
    old = baseline.manifest(baseline_id)
    new = candidate.manifest(candidate_id)
    for role, reader, manifest in (('baseline', baseline, old), ('candidate', candidate, new)):
        validate_manifest(manifest)
        if not manifest['published_catalog_complete']:
            issues.append({'reason': 'published_catalog_unproven', 'snapshot': role})
        decision = saved_decision(reader, manifest['id'])
        if not decision or decision['status'] != 'accepted':
            issues.append({'reason': 'snapshot_not_accepted', 'snapshot': role,
                           'decision': decision['reason'] if decision else 'missing'})

    before_fields, after_fields = proven_product_fields(old), proven_product_fields(new)
    totals = (old['reported_total'],new['reported_total'])
    fields = ('unique_skus','nutrition_observed_skus') if before_fields and after_fields else DEPTH_COUNTS
    measurements = {field: ((old[field],totals[0]),(new[field],totals[1])) for field in fields}
    if before_fields is None or after_fields is None:
        issues.append({'reason':'product_fields_unmeasured'})
    else:
        metric_name = {'price':'verified_priced_skus','availability':'availability_observed_skus','nutrition':'full_kbju'}
        for field in PROVEN_PRODUCT_FIELDS:
            before, after = before_fields[field], after_fields[field]
            measurements[metric_name.get(field,field)] = (
                (before['confirmed'],before['total']),(after['confirmed'],after['total']))
        for basis in ('100g','100ml'):
            before, after = before_fields['nutrition'], after_fields['nutrition']
            measurements['full_kbju_'+basis] = ((before['bases'][basis],before['total']),
                                                 (after['bases'][basis],after['total']))
    for field, ((before,before_total),(after,after_total)) in measurements.items():
        if after < before:
            issues.append({'reason':'depth_decreased','field':field,'before':before,'after':after})
        elif before_total and after_total and after * before_total < before * after_total:
            issues.append({'reason':'depth_share_decreased','field':field,
                           'before':[before,before_total],'after':[after,after_total]})
    if old['category_tree_observed'] and not new['category_tree_observed']:
        issues.append({'reason': 'category_tree_unproven'})
    if old['category_tree_observed'] and new['category_tree_observed']:
        current = {row['category']: row for row in new['categories']}
        for category in old['categories']:
            previous_size = category['observed_unique_skus']
            new_size = current.get(category['category'], {}).get('observed_unique_skus', 0)
            if new_size < previous_size:
                issues.append({'reason': 'category_depth_decreased', 'category': category['category'],
                               'before': previous_size, 'after': new_size})

    for sku in sorted(set(controls)):
        for role, reader, manifest in (('baseline', baseline, old), ('candidate', candidate, new)):
            clock = datetime.fromisoformat(manifest['end']) if manifest['end'] else None
            trace = reader.trace(manifest['id'], sku, clock=clock)
            if trace['state'] != 'comparable_price':
                issues.append({'reason': 'control_price_unproven', 'snapshot': role, 'sku': sku,
                               'state': trace['state']})

    return {'status': 'blocked' if issues else 'passed', 'issues': issues, 'scope': 'published_catalog_regression',
            'source': new['source'], 'store_id': new['store_id'], 'channel': new['channel'],
            'controls': len(set(controls)),
            'baseline': {k: old[k] for k in ('end', 'reported_total', *DEPTH_COUNTS)} | {'product_fields':before_fields},
            'candidate': {k: new[k] for k in ('end', 'reported_total', *DEPTH_COUNTS)} | {'product_fields':after_fields}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline_db', type=Path)
    parser.add_argument('baseline_snapshot')
    parser.add_argument('candidate_db', type=Path)
    parser.add_argument('candidate_snapshot')
    parser.add_argument('--sku', action='append', required=True, help='control SKU with a known comparable price')
    args = parser.parse_args()
    result = compare_release(CatalogSnapshots(args.baseline_db, read_only=True), args.baseline_snapshot,
                             CatalogSnapshots(args.candidate_db, read_only=True), args.candidate_snapshot, args.sku)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['status'] == 'passed' else 1


if __name__ == '__main__':
    sys.exit(main())
