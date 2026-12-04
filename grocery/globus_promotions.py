"""Native grouped promotion filters, separate from ordinary Globus categories.

Callers own guest-store readback, filter/listing total agreement and pagination
continuity. A root-20 listing alone does not echo the selected group.
"""
import re

from .models import now
from .normalize import clean


GROUPED_ROOT = 20
PROMOTION_SCOPE = "promotion_group"
PROMOTION_PATH = "/catalog/akcii-20/"
FILTERS_ROUTE = "catalog/filters"


def _positive_id(value):
    return type(value) is int and value > 0


def _identity(entry):
    from .globus_catalog import category_arguments
    if (not isinstance(entry, dict) or not _positive_id(entry.get("id"))
            or not isinstance(entry.get("title"), str) or not clean(entry["title"])):
        raise ValueError("globus_promotion_group_unverified")
    path = category_arguments(entry.get("path"))
    if path["url"] != entry["path"] or path["category_id"] != entry["id"]:
        raise ValueError("globus_promotion_group_unverified")
    return entry["id"], clean(entry["title"])


def promotion_group_selectors(entries):
    """Apply native X7's terminal selection to validated flat menu entries.

    Root20 is navigation only. Incomplete/deeper group subtrees cannot supply
    the native three-level selector and are omitted, together with ancestors.
    """
    if not isinstance(entries, list):
        raise ValueError("globus_promotion_group_unverified")
    indexed, children = {}, {}
    for entry in entries:
        node_id, _ = _identity(entry)
        parents = entry.get("parent_ids")
        if (node_id in indexed or not isinstance(parents, list)
                or any(not _positive_id(parent) for parent in parents)
                or len(set(parents)) != len(parents) or node_id in parents
                or type(entry.get("child_rows")) is not int or entry["child_rows"] < 0):
            raise ValueError("globus_promotion_group_unverified")
        indexed[node_id] = entry
        if parents:
            children.setdefault(parents[-1], []).append(node_id)
    root = indexed.get(GROUPED_ROOT)
    if root is None:
        return []
    if root["parent_ids"] or clean(root["title"]) != "Акции":
        raise ValueError("globus_promotion_group_unverified")

    def terminals(node_id):
        node = indexed[node_id]
        parents = node["parent_ids"]
        if not 1 <= len(parents) <= 3 or parents[0] != GROUPED_ROOT:
            return None
        for depth, parent_id in enumerate(parents):
            parent = indexed.get(parent_id)
            if parent is None or parent["parent_ids"] != parents[:depth]:
                return None
        direct = children.get(node_id, [])
        if len(direct) != node["child_rows"]:
            return None
        if not direct:
            return [node_id]
        result = []
        for child in direct:
            if indexed[child]["parent_ids"] != [*parents, node_id] or (leaves := terminals(child)) is None:
                return None
            result.extend(leaves)
        return result

    selectors = []
    for entry in entries:
        if entry["id"] == GROUPED_ROOT or GROUPED_ROOT not in entry["parent_ids"]:
            continue
        leaves = terminals(entry["id"])
        if leaves:
            selectors.append(entry | {"scope": PROMOTION_SCOPE, "category_ids": leaves,
                "ancestor_categories": [{"id": node_id, "title": clean(indexed[node_id]["title"])}
                                        for node_id in entry["parent_ids"][1:]]})
    return selectors


terminal_group_nodes = promotion_group_selectors


def promotion_group_identity(category):
    node_id, title = _identity(category)
    parents, leaves = category.get("parent_ids"), category.get("category_ids")
    ancestors = category.get("ancestor_categories")
    if (node_id == GROUPED_ROOT or category.get("scope") != PROMOTION_SCOPE
            or not isinstance(parents, list) or not 1 <= len(parents) <= 3 or parents[0] != GROUPED_ROOT
            or any(not _positive_id(parent) for parent in parents)
            or len(set(parents)) != len(parents) or node_id in parents
            or not isinstance(leaves, list) or not leaves or any(not _positive_id(leaf) for leaf in leaves)
            or len(set(leaves)) != len(leaves) or any(parent in leaves for parent in parents)
            or not isinstance(ancestors, list) or len(ancestors) != len(parents) - 1
            or type(category.get("child_rows")) is not int or category["child_rows"] < 0
            or (category["child_rows"] == 0 and leaves != [node_id])
            or (category["child_rows"] > 0 and node_id in leaves)):
        raise ValueError("globus_promotion_group_unverified")
    for parent_id, ancestor in zip(parents[1:], ancestors, strict=True):
        if (not isinstance(ancestor, dict) or type(ancestor.get("id")) is not int or ancestor["id"] != parent_id
                or not isinstance(ancestor.get("title"), str) or not clean(ancestor["title"])):
            raise ValueError("globus_promotion_group_unverified")
    return node_id, title, tuple(parents[1:]), list(leaves)


def validate_filters(response, category):
    """Verify the source's checked terminal IDs and the exact named target."""
    node_id, title, parents, leaves = promotion_group_identity(category)
    def reject():
        raise ValueError("globus_promotion_filters_unverified")
    data = response.get("data") if isinstance(response, dict) and not response.get("errors") else None
    roots = data.get("categories") if isinstance(data, dict) else None
    if not isinstance(roots, list) or not roots:
        reject()
    indexed, checked = {}, set()
    pending = [(node, ()) for node in reversed(roots)]
    while pending:
        node, ancestors = pending.pop()
        if (not isinstance(node, dict) or not _positive_id(current := node.get("id"))
                or current == GROUPED_ROOT or current in indexed or len(ancestors) >= 3
                or not isinstance(node.get("name"), str) or not clean(node["name"])
                or not isinstance(children := node.get("categories"), list)
                or type(node.get("is_checked")) is not bool):
            reject()
        indexed[current] = (node, ancestors)
        if not children and node["is_checked"]:
            checked.add(current)
        pending.extend((child, (*ancestors, current)) for child in reversed(children))
    target = indexed.get(node_id)
    if target is None or checked != set(leaves):
        reject()
    node, actual_parents = target
    if (clean(node["name"]) != title or actual_parents != parents or node["is_checked"] is not True
            or type(total := node.get("count")) is not int or total < 0):
        reject()
    for ancestor in category["ancestor_categories"]:
        parent = indexed.get(ancestor["id"])
        if parent is None or clean(parent[0]["name"]) != clean(ancestor["title"]):
            reject()
    for leaf in leaves:
        if leaf not in indexed:
            reject()
        if leaf != node_id and indexed[leaf][1][:len(parents) + 1] != (*parents, node_id):
            reject()
    return total


async def read_promotion_filters(provider, headers, category):
    _, _, _, leaves = promotion_group_identity(category)
    response = await provider.t.json(provider.base + FILTERS_ROUTE, method="POST", headers=headers,
        json={"category_id": GROUPED_ROOT, "category_ids": leaves}, follow_redirects=False)
    return validate_filters(response, category)


async def read_promotion_page(provider, headers, category, page, store_id):
    from .globus_catalog import CATEGORY_ROUTE, PAGE_SIZE, inspect_product, valid_page
    _, _, _, leaves = promotion_group_identity(category)
    if type(page) is not int or page < 1 or not isinstance(store_id, str) or not re.fullmatch(r"[1-9][0-9]{0,11}", store_id):
        raise ValueError("globus_promotion_group_unverified")
    arguments = {"url": PROMOTION_PATH, "category_id": GROUPED_ROOT, "category_ids": leaves,
                 "sort": "default", "include": ["category", "products"],
                 "pagination": {"per_page": PAGE_SIZE, "page": page}, "is_tag": False, "is_edlp": False}
    response = await provider.t.json(provider.base + CATEGORY_ROUTE, method="POST", headers=headers,
        json=arguments, follow_redirects=False)
    data = response.get("data") if isinstance(response, dict) and not response.get("errors") else None
    if not isinstance(data, dict):
        raise ValueError("globus_promotion_response_unverified")
    root, products = data.get("category"), data.get("products")
    if (not isinstance(root, dict) or type(root.get("id")) is not int or root["id"] != GROUPED_ROOT
            or clean(root.get("name")) != "Акции" or data.get("url") not in ("", PROMOTION_PATH)
            or not isinstance(products, dict) or not isinstance(items := products.get("items"), list)
            or any(not isinstance(item, dict) for item in items)):
        raise ValueError("globus_promotion_response_unverified")
    stamp = now()
    evidence = {"observed_at": stamp, "category_name": clean(root["name"]), "scope": PROMOTION_SCOPE,
                "category_ids": leaves, "pagination": products.get("pagination"),
                "products": [inspect_product(item, store_id=store_id, observed_at=stamp) for item in items]}
    valid_page(evidence, page)
    return evidence
