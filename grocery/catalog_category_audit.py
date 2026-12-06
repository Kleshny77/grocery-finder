"""Reconcile a retailer menu with bounded, separately witnessed SKU listings."""
from collections import Counter
from contextlib import closing
from typing import Annotated

from pydantic import BaseModel, Field

from .coverage_signals import stamp
from .deep_catalog import CATEGORY_SCOPE, branch_matches


SnapshotId = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
MAX_AUDIT_SECONDS = 900
DIFFERENCE_SAMPLE = 20


class CatalogCategoryAuditRequest(BaseModel):
    parent_start: SnapshotId
    parent_end: SnapshotId
    children: list[SnapshotId] = Field(max_length=100)
    link_verified_fields: bool = False


def listing_window(manifest):
    first = stamp(manifest['first_observed_at'])
    last = stamp(manifest['end'])
    checked = stamp(manifest['category_listing']['head_rechecked_at'])
    if first is not None and last is not None and checked is not None and first<=last<=checked:
        return first, checked
    return None


def sku_variants(pages):
    return [(row['sku'], ' '.join((row.get('name') or '').split()).casefold())
            for page in pages for row in page['rows']]


def reconcile_category(snapshots, request):
    ids = [request.parent_start, *request.children, request.parent_end]
    if len(set(ids))!=len(ids):
        raise ValueError('duplicate_snapshot')
    if not snapshots.path.is_file():
        raise ValueError('snapshot_unknown')
    with closing(snapshots.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deep_snapshots'").fetchone():
            raise ValueError('snapshot_unknown')
    contexts = [snapshots.context(ident) for ident in ids]
    parent, final_parent = contexts[0], contexts[-1]
    identity = ('source','channel','zone','schema','source_revision','sort','page_size',
                'menu_sha256','menu_first_observed_at')
    if any(context['scope']!=CATEGORY_SCOPE or not branch_matches(context['store'],parent['store'])
           or any(context.get(key)!=parent.get(key) for key in identity) for context in contexts):
        raise ValueError('snapshot_context_mismatch')

    navigation = parent['category']
    if final_parent['category']['id']!=navigation['id']:
        raise ValueError('parent_category_mismatch')
    child_categories = [ctx['category'] for ctx in contexts[1:-1]]
    child_ids = {child['id'] for child in child_categories}
    if len(child_ids)!=len(child_categories) or any(child['path'][:-1]!=navigation['path']
                                                    for child in child_categories):
        raise ValueError('child_category_mismatch')

    result = {
        'status':'inconclusive','scope':'published_category_reconciliation','reason':None,
        'source':parent['source'],'store_id':parent['store']['id'],'channel':parent['channel'],
        'parent_category_id':navigation['id'],'observed_child_ids':sorted(child_ids),
        'snapshot_ids':{'parent_start':ids[0],'parent_end':ids[-1],'children':request.children},
        'published_catalog_complete':False,'shelf_assortment_complete':False,'comparison':None,
    }
    if 'child_ids' not in navigation or 'child_ids' not in final_parent['category']:
        return result | {'reason':'child_navigation_unverified'}
    result['expected_child_ids'] = navigation['child_ids']
    if navigation!=final_parent['category']:
        return result | {'reason':'parent_navigation_changed'}
    expected = set(navigation['child_ids'])
    if not expected:
        raise ValueError('parent_has_no_children')
    if child_ids-expected:
        raise ValueError('child_category_mismatch')
    if missing := expected-child_ids:
        return result | {'reason':'missing_child_snapshots','missing_child_ids':sorted(missing)}

    manifests = [snapshots.manifest(ident) for ident in ids]
    unfinished = [m['category_listing']['id'] for m in manifests
                  if not m['category_listing']['declared_count_matched']]
    if unfinished:
        return result | {'reason':'snapshot_listing_incomplete','incomplete_category_ids':sorted(set(unfinished))}
    result['variant_windows_rechecked'] = all(m['category_listing']['head_variants_rechecked'] for m in manifests)
    windows = [listing_window(m) for m in manifests]
    if any(window is None for window in windows):
        return result | {'reason':'snapshot_time_unverified'}
    first, last = windows[0], windows[-1]
    result['observation_window'] = {'from':first[0].isoformat(),'to':last[1].isoformat()}
    if (any(not first[1]<start<=end<last[0] for start,end in windows[1:-1])
            or (last[1]-first[0]).total_seconds()>MAX_AUDIT_SECONDS):
        return result | {'reason':'snapshots_outside_observation_window'}

    pages = [snapshots.pages(ident) for ident in ids]
    starts, *children, ends = [sku_variants(listing) for listing in pages]
    if starts!=ends:
        return result | {'reason':'parent_changed'}
    if any(not name for listing in (starts,*children) for _,name in listing):
        return result | {'reason':'variant_identity_unverified'}
    child_memberships = Counter(sku for listing in children for sku,_ in listing)
    child_labels = {pair for listing in children for pair in listing}
    parent_labels = set(starts)
    parent_only = parent_labels-child_labels
    child_only = child_labels-parent_labels

    from .catalog_category_fields import listing_variant

    exact = [{variant for page in listing for row in page['rows'] if (variant := listing_variant(row))}
             for listing in pages]
    parent_variants = exact[0] & exact[-1]
    child_variants = set().union(*exact[1:-1])
    comparison = {
        'parent_unique_skus':len(parent_labels),
        'child_unique_skus':len(child_memberships),
        'parent_unique_variants':len(parent_variants),
        'child_unique_variants':len(child_variants),
        'parent_unresolved_variant_skus':len(parent_labels)-len(parent_variants),
        'child_unresolved_variant_skus':len(set(child_memberships)-{variant[0] for variant in child_variants}),
        'skus_in_multiple_children':sum(count>1 for count in child_memberships.values()),
        'parent_only_count':len(parent_only),'child_only_count':len(child_only),
        'parent_only_sku_sample':sorted({sku for sku,_ in parent_only})[:DIFFERENCE_SAMPLE],
        'child_only_sku_sample':sorted({sku for sku,_ in child_only})[:DIFFERENCE_SAMPLE],
    }
    different = bool(parent_only or child_only)
    return result | {'status':'different' if different else 'matched',
                     'reason':'category_membership_mismatch' if different else None,'comparison':comparison}
