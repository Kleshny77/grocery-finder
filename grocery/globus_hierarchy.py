"""Compare complete, address-bound observations of ordinary Globus sections."""

from collections import defaultdict
from contextlib import closing
import json
import sqlite3

from .catalog_category_audit import DIFFERENCE_SAMPLE
from .globus_fields import field_anchors


def complete_section_variants(progress_path, passes, cursors):
    eligible = {entry['key']:entry for entry in passes
                if entry['complete'] and entry['published_category']['read_scope'] == 'category_path'}
    if not eligible:
        return {}

    evidence = {}
    with closing(sqlite3.connect(progress_path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        records = db.execute('SELECT data FROM passes WHERE key IN (SELECT value FROM json_each(?))',
                             (json.dumps(list(eligible)),))
        for payload, in records:
            saved = json.loads(payload)
            summary = eligible[saved['key']]
            section = summary['published_category']
            cursor = cursors[section['path']]
            if (not saved['complete'] or cursor['status'] != 'complete'
                    or saved['store'] != summary['store'] or saved.get('published_category') != section
                    or saved.get('last_observed_at') is None or saved['last_observed_at'] != summary['last_observed_at']
                    or saved['total'] != summary['total'] or set(saved['ids']) != set(cursor['state']['seen_ids'])):
                continue
            anchors = field_anchors(saved)
            if set(anchors) != set(saved['ids']):
                continue
            variants = {(sku, item['name'].casefold(), item['product_path']) for sku, item in anchors.items()}
            evidence[section['id']] = (variants, saved['last_observed_at'])
    return evidence


def terminal_sections(parent, direct_children):
    children = direct_children[parent['id']]
    if len(children) != parent['child_rows']:
        return None
    if not children:
        return [parent]
    result = []
    for child in children:
        leaves = terminal_sections(child,direct_children)
        if leaves is None:
            return None
        result.extend(leaves)
    return result


def compare_sections(parent, sections, evidence):
    parent_variants, parent_checked = evidence[parent['id']]
    descendants = set()
    memberships = 0
    observed = [parent_checked]
    for section in sections:
        variants, checked = evidence[section['id']]
        descendants.update(variants)
        memberships += len(variants)
        observed.append(checked)
    parent_only = parent_variants - descendants
    child_only = descendants - parent_variants
    return {
        'category_ids':[section['id'] for section in sections],
        'unique_exact_variants':len(descendants),
        'overlapping_memberships':memberships-len(descendants),
        'parent_only_count':len(parent_only),
        'children_only_count':len(child_only),
        'parent_only_sku_sample':sorted({sku for sku,_,_ in parent_only})[:DIFFERENCE_SAMPLE],
        'children_only_sku_sample':sorted({sku for sku,_,_ in child_only})[:DIFFERENCE_SAMPLE],
        'first_pass_completed_at':min(observed),
        'last_pass_completed_at':max(observed),
    }


def hierarchy_progress(entries, evidence):
    ordinary = [entry for entry in entries if entry['read_scope'] == 'category_path']
    direct_children = defaultdict(list)
    for entry in ordinary:
        if entry['parent_ids']:
            direct_children[entry['parent_ids'][-1]].append(entry)
    result = []
    for parent in ordinary:
        children = direct_children[parent['id']]
        if not children or parent['id'] not in evidence:
            continue
        direct = children if len(children) == parent['child_rows'] else None
        terminal = terminal_sections(parent,direct_children)
        comparisons = {
            label:compare_sections(parent,sections,evidence)
            for label, sections in (('direct_sections',direct), ('terminal_sections',terminal))
            if sections is not None and all(section['id'] in evidence for section in sections)
        }
        if comparisons:
            result.append({
                'parent_id':parent['id'],
                'parent_title':parent['title'],
                'parent_unique_exact_variants':len(evidence[parent['id']][0]),
                'single_retailer_revision_verified':False,
                **comparisons,
            })
    return result
