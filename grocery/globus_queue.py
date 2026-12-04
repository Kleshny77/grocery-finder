"""Verify the address-bound catalog cursor and project the fields it has read."""

import hashlib
import json
import re

from .globus_availability import matching_storefront_status
from .globus_promotions import PROMOTION_SCOPE, promotion_group_identity, promotion_group_selectors


SCOPE = 'published_product_category'
GROUPED_ROOT = 20


def cursor_scope(state):
    if state['source'] != 'globus':
        return ()
    from .globus_catalog import category_arguments

    category = state.get('globus_category')
    if (state.get('scope') != SCOPE or state.get('sales_channel') != 'direct'
            or not isinstance(category, dict) or type(category.get('id')) is not int
            or not isinstance(category.get('title'), str) or not category['title'].strip()):
        raise ValueError('globus_category_context_unverified')
    path = category_arguments(category.get('path'))
    if path['url'] != category['path'] or path['category_id'] != category['id']:
        raise ValueError('globus_category_context_unverified')
    if category.get('scope') == PROMOTION_SCOPE:
        node_id, title, parents, leaves = promotion_group_identity(category)
        return (SCOPE, node_id, category['path'], PROMOTION_SCOPE, tuple(leaves), parents, title,
                tuple((ancestor['id'], ancestor['title']) for ancestor in category['ancestor_categories']))
    if GROUPED_ROOT in [category['id'], *category.get('parent_ids', ())]:
        raise ValueError('globus_grouped_facet_unverified')
    return SCOPE, category['id'], category['path']


def menu_projection(report):
    from .globus_catalog import category_arguments

    if (report.get('source') != 'globus' or report.get('selected_context_verified') is not True
            or report.get('status') != 'observed' or not isinstance(report.get('nodes'), list)
            or not report['nodes'] or report.get('navigation_rows') != len(report['nodes'])):
        raise ValueError('globus_navigation_unverified')
    entries = []
    seen = set()
    for node in report['nodes']:
        path = category_arguments(node.get('url'))
        if (type(node.get('id')) is not int or node['id'] in seen or node['id'] != path['category_id']
                or not isinstance(node.get('name'), str) or not node['name'].strip()
                or not isinstance(node.get('parent_ids'), list)
                or not all(type(parent) is int and parent in seen for parent in node['parent_ids'])
                or type(node.get('child_rows')) is not int or node['child_rows'] < 0):
            raise ValueError('globus_navigation_unverified')
        seen.add(node['id'])
        entries.append({'id':node['id'], 'path':path['url'], 'title':node['name'],
                        'parent_ids':node['parent_ids'], 'child_rows':node['child_rows'],
                        'read_scope':'grouped_facet' if GROUPED_ROOT in [node['id'], *node['parent_ids']]
                        else 'category_path'})
    groups = {category['id']:category for category in promotion_group_selectors(entries)}
    entries = [(groups[entry['id']] | {'read_scope':PROMOTION_SCOPE}) if entry['id'] in groups else entry
               for entry in entries]
    signature = hashlib.sha256(json.dumps(sorted(entries, key=lambda entry: entry['id']),
                                          sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return entries, signature


def validate_batch(state, previous, pages_read):
    from .globus_catalog import PAGE_SIZE, SKU

    def reject():
        raise ValueError('globus_page_batch_unverified')

    generation = state.get('globus_generation')
    if (not previous or cursor_scope(previous) != cursor_scope(state)
            or not isinstance(generation, str) or not re.fullmatch(r'[0-9a-f]{32}', generation)
            or previous.get('globus_generation') != generation):
        reject()
    total, offset, following = (state.get(key) for key in ('total_index_hits', 'offset', 'next_offset'))
    ids, seen = state.get('product_ids'), previous.get('seen_ids')
    if (type(total) is not int or type(offset) is not int or not 0 <= offset <= total
            or offset % PAGE_SIZE or offset != previous.get('next_offset')
            or previous.get('total_index_hits') not in (None, total)
            or type(pages_read) is not int or not 1 <= pages_read <= 3
            or state.get('pages_read') != pages_read
            or not isinstance(ids, list) or not isinstance(seen, list)
            or any(not isinstance(sku, str) or sku == '0' or not SKU.fullmatch(sku) for sku in (*ids, *seen))
            or len(ids) != len(set(ids)) or len(seen) != offset or len(set(seen)) != offset
            or set(seen).intersection(ids)):
        reject()
    end = offset + len(ids)
    if (len(ids) != min(pages_read * PAGE_SIZE, total - offset)
            or pages_read != max(1, (len(ids) + PAGE_SIZE - 1) // PAGE_SIZE)
            or (not ids and (offset or total))
            or following != (end if end < total else None)
            or (following is not None and type(following) is not int)):
        reject()
    if (state.get('globus_head') != (previous.get('globus_head') if offset else ids[:PAGE_SIZE])
            or state.get('globus_boundary') != ids[(pages_read - 1) * PAGE_SIZE:]):
        reject()
    if state['globus_category'].get('scope') == PROMOTION_SCOPE:
        from .catalog_progress import card_observed_time
        checked = card_observed_time(state.get('globus_filter_observed_at'))
        if (type(state.get('globus_filter_total')) is not int or state['globus_filter_total'] != total
                or checked is None or not 0 <= state['read_at'] - checked <= 300):
            reject()


def status_cards(state, result, ids):
    if (result is None or result.source != 'globus' or result.read_method != 'api'
            or result.cache_hit or result.status not in {'ok','partial'}):
        return {}
    availability = result.browser_evidence.get('globus_availability') or {}
    variants = result.browser_evidence.get('globus_variants') or {}
    result_cards = {}
    for sku in ids:
        variant = variants.get(sku) or {}
        status = availability.get(sku)
        published = matching_storefront_status(status, sku=sku, store_id=state['store']['id'])
        if not published:
            continue
        result_cards[sku] = {'observed_at':status['observed_at'], 'published_availability':published,
                             'availability_scope':status['scope'], 'exact_variant':variant.get('exact_variant') is True,
                             'physical_stock_verified':False}
    return result_cards
