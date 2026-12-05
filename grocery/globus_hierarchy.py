"""Compare complete, address-bound observations of ordinary Globus sections."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import json
import sqlite3

from .catalog_category_audit import DIFFERENCE_SAMPLE
from .globus_fields import field_anchors


@dataclass(frozen=True)
class SectionObservation:
    ids: frozenset[str]
    variants: frozenset[tuple[str, str, str]]
    observed_at: float

    def unresolved_ids(self):
        return self.ids.difference(sku for sku, _, _ in self.variants)


def complete_section_observations(progress_path, passes, cursors):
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
            variants = frozenset((sku, item['name'].casefold(), item['product_path']) for sku, item in anchors.items())
            evidence[section['id']] = SectionObservation(frozenset(saved['ids']), variants, saved['last_observed_at'])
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


def compare_sections(parent, sections, evidence, *, exact_variants):
    def keys(observation):
        if exact_variants:
            return observation.variants
        return {(sku,) for sku in observation.ids}

    parent_observation = evidence[parent['id']]
    parent_keys = keys(parent_observation)
    descendants = set()
    memberships = 0
    observed = [parent_observation.observed_at]
    for section in sections:
        observation = evidence[section['id']]
        section_keys = keys(observation)
        descendants.update(section_keys)
        memberships += len(section_keys)
        observed.append(observation.observed_at)
    parent_only = parent_keys - descendants
    child_only = descendants - parent_keys
    return {
        'category_ids':[section['id'] for section in sections],
        ('unique_exact_variants' if exact_variants else 'unique_skus'):len(descendants),
        'overlapping_memberships':memberships-len(descendants),
        'parent_only_count':len(parent_only),
        'children_only_count':len(child_only),
        'parent_only_sku_sample':sorted({key[0] for key in parent_only})[:DIFFERENCE_SAMPLE],
        'children_only_sku_sample':sorted({key[0] for key in child_only})[:DIFFERENCE_SAMPLE],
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
        available = {
            label:sections
            for label, sections in (('direct_sections',direct), ('terminal_sections',terminal))
            if sections is not None and all(section['id'] in evidence for section in sections)
        }
        if not available:
            continue
        observed_parent = evidence[parent['id']]
        unresolved_parent = observed_parent.unresolved_ids()
        published_skus, exact_comparisons = {}, {}
        for label, sections in available.items():
            unresolved_children = set().union(*(evidence[section['id']].unresolved_ids() for section in sections))
            published_skus[label] = {
                **compare_sections(parent, sections, evidence, exact_variants=False),
                'parent_unresolved_variant_count':len(unresolved_parent),
                'children_unresolved_variant_count':len(unresolved_children),
            }
            if not unresolved_parent and not unresolved_children:
                exact_comparisons[label] = compare_sections(parent, sections, evidence, exact_variants=True)
        result.append({
            'parent_id':parent['id'],
            'parent_title':parent['title'],
            'parent_unique_published_skus':len(observed_parent.ids),
            'parent_unique_exact_variants':len(observed_parent.variants),
            'single_retailer_revision_verified':False,
            'published_sku_reconciliation':published_skus,
            **exact_comparisons,
        })
    return result
