from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from grocery.budget import Budget, BudgetExceeded, consume, current_budget
from grocery.globus_promotions import (PROMOTION_SCOPE, promotion_group_selectors, read_promotion_filters,
                                      read_promotion_page, validate_filters)
from grocery.providers import Globus


COOK = 2020121411
READY = 2011190269
COOK_LEAVES = [2033941439, 2003220331, 2003220332]
READY_LEAVES = [2024361505, 2021190271, 2024361521, 2021190270, 2024385753, 2024361621]


def menu():
    def node(node_id, title, parents, children):
        return {"id": node_id, "title": title, "path": f"/catalog/fixture-{node_id}/",
                "parent_ids": parents, "child_rows": children, "read_scope": "grouped_facet"}
    result = [node(20, "Акции", [], 2), node(2010121409, "Собственное производство", [20], 1),
              node(COOK, "Кулинария", [20, 2010121409], 3)]
    result += [node(node_id, title, [20, 2010121409, COOK], 0) for node_id, title in
               zip(COOK_LEAVES, ["Завтраки", "Салаты и закуски", "Вторые блюда"])]
    result.append(node(READY, "Готовая еда", [20], 6))
    result += [node(node_id, title, [20, READY], 0) for node_id, title in zip(READY_LEAVES,
               ["Завтраки", "Салаты и закуски", "Вторые блюда", "Роллы и суши", "Десерты и выпечка", "Блинчики, сэндвичи, онигири"])]
    result.append(node(117, "Обычная категория", [], 0))
    return result


def category(node_id=COOK):
    return next(row for row in promotion_group_selectors(menu()) if row["id"] == node_id)


def filters(node_id=COOK):
    rows = menu(); target = category(node_id); tree = {}
    for row in rows:
        if row["id"] == 20 or 20 not in row["parent_ids"]:
            continue
        checked = (row["id"] == node_id or row["id"] in target["category_ids"]
                   or row["id"] in target["parent_ids"])
        tree[row["id"]] = {"id": row["id"], "name": row["title"], "categories": [],
                            "is_checked": checked, "count": 0, "url": "/catalog/akcii-20/"}
    roots = []
    for row in rows:
        if row["id"] not in tree:
            continue
        (roots if row["parent_ids"] == [20] else tree[row["parent_ids"][-1]]["categories"]).append(tree[row["id"]])
    tree[node_id]["count"] = 5 if node_id == COOK else 7
    # Native child counts overlap: 1+3+2 is not the selected group's total5.
    for leaf, count in zip(COOK_LEAVES, [1, 3, 2]):
        tree[leaf]["count"] = count
    return {"data": {"categories": roots, "filters": [], "tabs": [], "tags": []}}


def find_node(response, node_id):
    pending = list(response["data"]["categories"])
    while pending:
        row = pending.pop()
        if row["id"] == node_id:
            return row
        pending.extend(row["categories"])
    raise AssertionError(node_id)


def listing(total=5, url=""):
    return {"data": {"category": {"id": 20, "name": "Акции"}, "url": url, "promo_card": None,
        "products": {"pagination": {"page": 1, "per_page": 40, "total": total,
                                    "total_page": 1 if total else 0},
                     "items": [{"id": str(1000+i), "name_optional": "Творог", "name_required": "180г",
                                "state_id": 1, "active": True} for i in range(total)]}}}


class Transport:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    async def json(self, url, **kwargs):
        consume()
        self.calls.append((url, deepcopy(kwargs)))
        if self.error:
            raise self.error
        return deepcopy(self.response)


def provider(transport):
    return SimpleNamespace(t=transport, base=Globus.base)


def test_native_terminal_groups_keep_source_order_identity_and_exclude_root_and_ordinary():
    rows=menu();before=deepcopy(rows);selected=promotion_group_selectors(rows)
    by_id={row["id"]:row for row in selected}
    assert 20 not in by_id and 117 not in by_id
    assert by_id[COOK]["category_ids"] == COOK_LEAVES
    assert by_id[READY]["category_ids"] == READY_LEAVES
    assert by_id[COOK_LEAVES[0]]["category_ids"] == [COOK_LEAVES[0]]
    assert by_id[COOK]["ancestor_categories"] == [{"id":2010121409,"title":"Собственное производство"}]
    assert all(row["scope"] == PROMOTION_SCOPE for row in selected)
    assert rows == before


def test_unresolved_or_deeper_groups_are_not_converted_to_guessed_terminal_ids():
    rows=menu();leaf=next(row for row in rows if row["id"] == COOK_LEAVES[0]);leaf["child_rows"]=1
    rows.append({"id":99,"title":"Слишком глубоко","path":"/catalog/fixture-99/",
                 "parent_ids":[20,2010121409,COOK,leaf["id"]],"child_rows":0})
    ids={row["id"] for row in promotion_group_selectors(rows)}
    assert not {99,leaf["id"],COOK,2010121409} & ids
    assert READY in ids


@pytest.mark.parametrize("node_id,total", [(COOK,5),(READY,7),(COOK_LEAVES[0],0)])
def test_strict_filter_metadata_checks_terminal_set_and_uses_target_count(node_id,total):
    response=filters(node_id)
    if node_id not in (COOK,READY):
        find_node(response,node_id)["count"]=0
    original=deepcopy(response)
    assert validate_filters(response,category(node_id)) == total
    assert response == original


@pytest.mark.parametrize("mutation", ["extra_leaf","missing_leaf","wrong_title","wrong_parent_title",
                                     "wrong_parent_chain","target_unchecked","bool_count","negative_count",
                                     "string_id","bool_checked","duplicate_id","missing_children"])
def test_unconfirmed_or_aliased_filter_selection_is_rejected(mutation):
    response=filters();target=find_node(response,COOK)
    if mutation=="extra_leaf":find_node(response,READY_LEAVES[0])["is_checked"]=True
    elif mutation=="missing_leaf":find_node(response,COOK_LEAVES[0])["is_checked"]=False
    elif mutation=="wrong_title":target["name"]="Другая категория"
    elif mutation=="wrong_parent_title":find_node(response,2010121409)["name"]="Другая группа"
    elif mutation=="wrong_parent_chain":
        find_node(response,2010121409)["categories"].remove(target);response["data"]["categories"].append(target)
    elif mutation=="target_unchecked":target["is_checked"]=False
    elif mutation=="bool_count":target["count"]=True
    elif mutation=="negative_count":target["count"]=-1
    elif mutation=="string_id":target["id"]=str(COOK)
    elif mutation=="bool_checked":target["is_checked"]=1
    elif mutation=="duplicate_id":target["categories"].append(deepcopy(target["categories"][0]))
    else:del target["categories"][0]["categories"]
    with pytest.raises(ValueError,match="globus_promotion_filters_unverified"):
        validate_filters(response,category())


@pytest.mark.asyncio
async def test_filters_read_uses_only_the_official_native_body():
    transport=Transport(filters());headers={"X-App-Id":"public-fixture"}
    assert await read_promotion_filters(provider(transport),headers,category()) == 5
    assert transport.calls == [(Globus.base+"catalog/filters", {"method":"POST","headers":headers,
        "json":{"category_id":20,"category_ids":COOK_LEAVES},"follow_redirects":False})]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["", "/catalog/akcii-20/"])
async def test_promotion_page_keeps_root_echo_and_exact_product_parser_without_stock_inference(url):
    transport=Transport(listing(url=url));headers={"X-App-Id":"public-fixture"}
    page=await read_promotion_page(provider(transport),headers,category(),1,"5102")
    assert page["scope"]==PROMOTION_SCOPE and page["category_ids"]==COOK_LEAVES
    assert page["category_name"]=="Акции" and len(page["products"])==5
    assert page["products"][0]["catalog_availability"]["physical_stock_verified"] is False
    assert page["products"][0]["catalog_availability"]["observed_at"]==page["observed_at"]
    assert "ordinary_price_rub" not in page["products"][0]
    body=transport.calls[0][1]["json"]
    assert body=={"url":"/catalog/akcii-20/","category_id":20,"category_ids":COOK_LEAVES,
                  "sort":"default","include":["category","products"],
                  "pagination":{"page":1,"per_page":40},"is_tag":False,"is_edlp":False}


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["wrong_root","wrong_name","wrong_url","duplicate_sku","wrong_page","wrong_total"])
async def test_unverified_root_or_page_is_rejected(mutation):
    response=listing()
    if mutation=="wrong_root":response["data"]["category"]["id"]=COOK
    elif mutation=="wrong_name":response["data"]["category"]["name"]="Другая категория"
    elif mutation=="wrong_url":response["data"]["url"]="/catalog/fixture-2020121411/"
    elif mutation=="duplicate_sku":response["data"]["products"]["items"][1]["id"]="1000"
    elif mutation=="wrong_page":response["data"]["products"]["pagination"]["page"]=2
    else:response["data"]["products"]["pagination"]["total"]=6
    with pytest.raises(ValueError):
        await read_promotion_page(provider(Transport(response)),{},category(),1,"5102")


@pytest.mark.asyncio
@pytest.mark.parametrize("status",[403,429])
async def test_refusals_propagate_without_an_automatic_second_request(status):
    request=httpx.Request("POST",Globus.base+"catalog/filters")
    response=httpx.Response(status,request=request)
    error=httpx.HTTPStatusError("fixture",request=request,response=response)
    transport=Transport(error=error)
    with pytest.raises(httpx.HTTPStatusError):
        await read_promotion_filters(provider(transport),{},category())
    assert len(transport.calls)==1


@pytest.mark.asyncio
async def test_request_budget_is_not_reset_by_the_group_reader():
    transport=Transport(filters());token=current_budget.set(Budget(0))
    try:
        with pytest.raises(BudgetExceeded):
            await read_promotion_filters(provider(transport),{},category())
    finally:current_budget.reset(token)
    assert transport.calls==[]
