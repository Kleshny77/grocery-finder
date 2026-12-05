import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import time
from zoneinfo import ZoneInfo

import pytest

from grocery.budget import consume
from grocery.engine import Engine
from grocery import globus_catalog
from tests.test_globus_catalog import CatalogTransport, PATH, native_product
from tests.test_magnolia_category import category_api


STORE_ID = "5017"
ADDRESS = "Москва, Контрольная улица, 9"
LOCATION = {"address": ADDRESS, "latitude": 55.8, "longitude": 37.7, "radius_m": 100}
PROMOTION_PATH = "/catalog/akcii-20/"
PROMOTION_CHILD_PATH = PROMOTION_PATH + "skidki-21/"


class GlobusQueueTransport(CatalogTransport):
    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        if url.endswith("/header"):
            consume()
            assert self.selected and headers["X-App-Id"] in self.app_ids
            assert method == "POST" and json == {"include": ["dropdown", "menu"]}
            assert kwargs["follow_redirects"] is False
            self.calls.append(("header", method, deepcopy(json)))
            return {"data": {"menu": {"catalog": [
                {"id": 117, "name": "Контрольная категория", "url": PATH},
                {"id": 20, "name": "Акции", "url": PROMOTION_PATH, "categories": [
                    {"id": 21, "name": "Скидки", "url": PROMOTION_CHILD_PATH},
                ]},
            ]}}}
        payload = await super().json(url, method=method, headers=headers, json=json, **kwargs)
        if url.endswith("/directories/stores"):
            payload["data"]["stores"][0].update(
                full_addr=ADDRESS, location={"latitude": LOCATION["latitude"], "longitude": LOCATION["longitude"]},
            )
        return payload


class PromotionQueueTransport(GlobusQueueTransport):
    def __init__(self, total=45, *, filter_total=None, listing_total=None, wrong_ids=False,
                 group_children=False, **kwargs):
        super().__init__(total=total, **kwargs)
        self.filter_total = total if filter_total is None else filter_total
        self.listing_total = total if listing_total is None else listing_total
        self.wrong_ids, self.group_children = wrong_ids, group_children
        self.filter_reads = 0

    async def json(self, url, *, method="GET", headers=None, json=None, **kwargs):
        if url.endswith("/catalog/filters"):
            consume();self.filter_reads += 1
            assert self.selected and method == "POST" and kwargs["follow_redirects"] is False
            assert json == {"category_id":20,"category_ids":[22 if self.group_children else 21]}
            self.calls.append(("catalog/filters",method,deepcopy(json)))
            target={"id":21,"name":"Скидки","is_checked":True,"count":self.filter_total,"categories":[]}
            if self.group_children:
                target["categories"]=[{"id":22,"name":"Подгруппа","is_checked":True,
                                        "count":self.filter_total,"categories":[]}]
            roots=[target]
            if self.wrong_ids:
                roots.append({"id":99,"name":"Другой фильтр","is_checked":True,"count":1,"categories":[]})
            return {"data":{"categories":roots}}
        if url.endswith("/catalog:product-list") and json.get("category_id") == 20:
            consume()
            assert self.selected and method == "POST" and kwargs["follow_redirects"] is False
            number=json["pagination"]["page"]
            assert json == {"url":PROMOTION_PATH,"category_id":20,
                            "category_ids":[22 if self.group_children else 21],"sort":"default",
                            "include":["category","products"],"is_tag":False,"is_edlp":False,
                            "pagination":{"page":number,"per_page":40}}
            self.calls.append(("catalog:product-list",method,deepcopy(json)))
            self.list_pages.append(number)
            products=[native_product(i) for i in range((number-1)*40,min(number*40,self.listing_total))]
            for item in products:item["price_representation"]["style"]="regular"
            return {"data":{"category":{"id":20,"name":"Акции"},"url":"",
                            "products":{"items":products,"pagination":{"page":number,"per_page":40,
                             "total":self.listing_total,"total_page":(self.listing_total+39)//40}}}}
        result=await super().json(url,method=method,headers=headers,json=json,**kwargs)
        if url.endswith("/header") and self.group_children:
            result["data"]["menu"]["catalog"][1]["categories"][0]["categories"]=[
                {"id":22,"name":"Подгруппа","url":PROMOTION_CHILD_PATH+"small-22/"}]
        return result


def storefront_states(page, data):
    items = data["products"]["items"]
    for product in items[1:]:
        product["state_id"] = 1
    if page == 2:
        items[0].update(state_id=2, active=False)


def swap_opening_rows(page, data):
    assert page == 1
    items = data["products"]["items"]
    items[0], items[1] = items[1], items[0]


async def submit(api, *, requests, **body):
    async with asyncio.timeout(10):
        result = (await api.post("/api/catalog-queue/continue", json={
            "max_requests": requests, "budget_seconds": 25, "max_pages": 1, **body,
        })).raise_for_status().json()
        while result.get("status") == "running":
            result = (await api.get(f"/api/catalog-queue/jobs/{result['job_id']}")).raise_for_status().json()
        return result


async def plan(api, *, paths=(PATH,)):
    selection = {"store_id": STORE_ID, "location": LOCATION}
    if paths is not None:
        selection["paths"] = list(paths)
    return await submit(api, requests=6, globus_categories=selection)


async def progress(api):
    return (await api.get("/api/catalog-progress", params={
        "globus_store_id": STORE_ID,
    })).raise_for_status().json()


def observed_prices(engine):
    with engine.price_history.connect() as db:
        rows = db.execute("SELECT identity, observed, price FROM prices").fetchall()
    prices = {key: (observed, price) for key, observed, price in rows}
    assert len(prices) == len(rows)
    return prices


async def first_pass(api, engine, transport):
    registered = await plan(api)
    assert registered["status"] == "categories_queued"
    assert registered["request_budget"]["used"] == len(transport.calls) == 6
    assert transport.list_pages == []
    category, = registered["categories"]
    assert category["path"] == PATH and category["status"] == "pending"
    queue_id = category["queue_id"]
    row = engine.catalog_queue.get(queue_id)
    result = await submit(api, requests=6, queue_id=queue_id, expected_last_attempt=row["last_attempt"])
    assert result["request_budget"]["used"] == len(transport.calls) - 6 == 6
    assert transport.list_pages == [1]
    assert result["continuation"]["next_position"] == 40
    assert result["continuation"]["exact_prices_on_pages"] == 40
    return engine.catalog_queue.get(queue_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('cross_midnight',[False,True],ids=['same_day','across_midnight'])
async def test_selected_branch_category_continues_after_engine_reopens(tmp_path, monkeypatch, cross_midnight):
    clock = []
    if cross_midnight:
        midnight = datetime.now(ZoneInfo('Europe/Moscow')).replace(hour=0,minute=0,second=0,microsecond=0)
        clock.append(midnight.timestamp()-2)
        monkeypatch.setattr(time,'time',lambda:clock[0])
        monkeypatch.setattr(globus_catalog,'now',lambda:datetime.fromtimestamp(clock[0],timezone.utc).isoformat())
    initial = GlobusQueueTransport(mutate=storefront_states)
    engine = Engine(tmp_path)
    engine.transport.json = initial.json
    try:
        async with category_api(engine) as api:
            row = await first_pass(api, engine, initial)
            saved = (await progress(api))["passes"][0]
            assert saved["total"] == 45 and saved["unique_products_read"] == 40
            assert saved["percent"] == 88.9 and not saved["complete"]
            original_prices = observed_prices(engine)
            assert len(original_prices) == 40
            assert {price for _, price in original_prices.values()} == {109.9}
    finally:
        await engine.transport.close()

    if clock:
        clock[0] += 4
    resumed = GlobusQueueTransport(mutate=storefront_states, price=11990)
    engine = Engine(tmp_path)
    engine.transport.json = resumed.json
    try:
        async with category_api(engine) as api:
            result = await submit(api, requests=7, queue_id=row["id"], expected_last_attempt=row["last_attempt"])
            assert result["request_budget"]["used"] == len(resumed.calls) == 7
            assert resumed.list_pages == [1, 2]
            assert result["continuation"]["next_position"] is None
            assert result["continuation"]["exact_prices_on_pages"] == 5
            assert not result["continuation"]["full_assortment_verified"]
            current = engine.catalog_queue.get(row["id"])
            assert current["status"] == "complete"
            assert current["state"]["globus_generation"] == row["state"]["globus_generation"]

            ledger = await progress(api)
            saved, = ledger["passes"]
            assert saved["scope"] == "published_product_category"
            assert saved["published_category"]["path"] == PATH
            assert saved["total"] == saved["unique_products_read"] == 45
            assert saved["complete"] and saved["percent"] == 100
            assert saved["sku_price_observations"] == {
                "with_saved_price_evidence": 45, "without_saved_price_evidence": 0,
            }
            assert saved["catalog_availability_counts"] == {
                "available": 43, "temporarily_unavailable": 1, "unknown": 1,
            }
            fields = saved["catalog_field_coverage"]
            assert fields["availability"] == {"confirmed": 44, "total": 45}
            assert fields["price"] == fields["exact_name"] == {"confirmed": 45, "total": 45}
            for field in ("working_photo", "nutrition", "complete_card"):
                assert fields[field]["confirmed"] == 0
            assert not saved["physical_shelf_verified"]
            assert not saved["full_assortment_verified"]
            assert not saved["single_retailer_revision_verified"]
            assert ledger["globus_menu"]["unique_catalog_skus_observed"] == 45
            assert ledger["globus_menu"]["entry_statuses"] == {"complete": 1, "grouped_facet_unverified": 1, "not_queued": 1}
            assert ledger["globus_menu"]["ordinary_sections"] == {"completed": 1, "total": 1}

            prices = observed_prices(engine)
            assert len(prices) == 45
            assert {key: prices[key] for key in original_prices} == original_prices
            assert {prices[key][1] for key in prices.keys() - original_prices.keys()} == {119.9}
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_boundary", [True, False], ids=["changed_order", "wrong_branch_readback"])
async def test_unverified_continuation_does_not_replace_published_evidence(tmp_path, changed_boundary):
    initial = GlobusQueueTransport(mutate=storefront_states)
    engine = Engine(tmp_path)
    engine.transport.json = initial.json
    try:
        async with category_api(engine) as api:
            row = await first_pass(api, engine, initial)
            original_prices = observed_prices(engine)
            original_fields = (await progress(api))["passes"][0]["catalog_field_coverage"]
    finally:
        await engine.transport.close()

    resumed = GlobusQueueTransport(
        mutate=swap_opening_rows if changed_boundary else storefront_states,
        wrong_after=not changed_boundary,
        price=29990,
    )
    engine = Engine(tmp_path)
    engine.transport.json = resumed.json
    try:
        async with category_api(engine) as api:
            result = await submit(api, requests=7, queue_id=row["id"], expected_last_attempt=row["last_attempt"])
            assert result["pages_read"] == 0
            current = engine.catalog_queue.get(row["id"])["state"]
            assert current["store"] == row["state"]["store"]
            assert current["globus_category"] == row["state"]["globus_category"]
            if changed_boundary:
                assert resumed.list_pages == [1]
                assert result["status"] == "index_restarted"
                assert result["reason"] == "globus_category_boundary_changed"
                assert result["next_position"] == current["next_offset"] == 0
                assert current["globus_generation"] != row["state"]["globus_generation"]
                assert current["seen_ids"] == []
            else:
                assert resumed.list_pages == [1, 2]
                assert result["status"] == "context_changed"
                assert result["read_failure"] == {"stage": "context_after", "code": "context_changed"}
                assert current["globus_generation"] == row["state"]["globus_generation"]
                assert current["next_offset"] == 40 and current["seen_ids"] == row["state"]["seen_ids"]
            saved, = (await progress(api))["passes"]
            assert saved["published_category"]["generation"] == row["state"]["globus_generation"]
            assert saved["total"] == 45 and saved["unique_products_read"] == 40
            assert not saved["complete"]
            assert saved["catalog_field_coverage"] == original_fields
            assert observed_prices(engine) == original_prices
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_selected_branch_category_reads_published_model_name_with_empty_suffix(tmp_path):
    def named_model(page, data):
        [model] = data["products"]["items"]
        model.update(name_optional="Газонокосилка аккумуляторная Karcher LMO 18-33 Battery Set",
                     name_required="",url="/products/karcher-lmo-18-33-battery-set-10000/",
                     state_id=2,active=False)

    transport = GlobusQueueTransport(total=1, mutate=named_model)
    engine = Engine(tmp_path)
    engine.transport.json = transport.json
    try:
        async with category_api(engine) as api:
            [chosen] = (await plan(api))["categories"]
            result = await submit(api, requests=6, queue_id=chosen["queue_id"])
            assert result["continuation"]["exact_prices_on_pages"] == 1
            [saved] = (await progress(api))["passes"]
            assert saved["catalog_field_coverage"]["exact_name"] == {"confirmed":1,"total":1}
            assert saved["catalog_field_coverage"]["price"] == {"confirmed":1,"total":1}
            assert saved["catalog_availability_counts"]["temporarily_unavailable"] == 1
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_promotion_root_stays_unverified_but_resolved_groups_can_be_queued(tmp_path):
    transport = GlobusQueueTransport()
    engine = Engine(tmp_path)
    engine.transport.json = transport.json
    try:
        async with category_api(engine) as api:
            rejected = await plan(api, paths=(PATH, PROMOTION_PATH))
            assert rejected["status"] == "globus_grouped_facet_unverified"
            assert engine.catalog_queue.rows() == []
            assert (await progress(api))["globus_menu"] is None

            entire_menu = await plan(api, paths=None)
            assert entire_menu["status"] == "categories_queued"
            assert [category["path"] for category in entire_menu["categories"]] == [PATH, PROMOTION_CHILD_PATH]
            menu = (await progress(api))["globus_menu"]
            assert menu["navigation_entries"] == 3
            assert menu["entry_statuses"] == {"pending": 2, "grouped_facet_unverified": 1}
            assert menu["ordinary_sections"] == {"completed": 0, "total": 1}
            assert not menu["full_assortment_verified"]
            assert len(transport.calls) == 12 and transport.list_pages == []
    finally:
        await engine.transport.close()


@pytest.mark.asyncio
async def test_group_packets_confirm_filter_and_totals_with_one_extra_request_per_packet(tmp_path):
    queue_id=None
    for offset,requests,expected_pages in [(0,7,[1]),(40,8,[1,2]),(80,9,[1,2,3])]:
        transport=PromotionQueueTransport(total=85)
        engine=Engine(tmp_path);engine.transport.json=transport.json
        try:
            async with category_api(engine) as api:
                if offset==0:
                    registered=await plan(api,paths=(PROMOTION_CHILD_PATH,))
                    queue_id=registered["categories"][0]["queue_id"]
                    old=engine.catalog_queue.get(queue_id)
                    before=len(transport.calls)
                    low=await submit(api,requests=6,queue_id=queue_id,expected_last_attempt=old["last_attempt"])
                    assert low["status"]=="request_budget" and len(transport.calls)==before
                row=engine.catalog_queue.get(queue_id)
                before=len(transport.calls)
                result=await submit(api,requests=requests,queue_id=queue_id,expected_last_attempt=row["last_attempt"])
                assert result["request_budget"]["used"]==len(transport.calls)-before==requests
                assert transport.filter_reads==1 and transport.list_pages==expected_pages
                current=engine.catalog_queue.get(queue_id)
                assert current["state"]["globus_category"]["scope"]=="promotion_group"
                assert current["state"]["globus_category"]["category_ids"]==[21]
                assert current["state"]["globus_filter_total"]==85
                assert current["unique_products_read"]==min(offset+40,85)
                ledger=await progress(api)
                assert ledger["globus_menu"]["unique_catalog_skus_observed"]==min(offset+40,85)
                assert ledger["globus_menu"]["read_scope_statuses"]["category_path"]=={"not_queued":1}
                assert ledger["globus_menu"]["ordinary_sections"] == {"completed": 0, "total": 1}
                assert ledger["globus_menu"]["read_scope_statuses"]["grouped_facet"]=={"grouped_facet_unverified":1}
                if offset==80:
                    assert current["status"]=="complete" and len(observed_prices(engine))==85
                    assert ledger["globus_menu"]["read_scope_statuses"]["promotion_group"]=={"complete":1}
        finally:await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault",["ids","filter_total","listing_total"])
@pytest.mark.parametrize("resumed",[False,True])
async def test_unconfirmed_group_or_conflicting_total_never_advances_accepted_cursor(tmp_path,fault,resumed):
    engine=Engine(tmp_path);initial=PromotionQueueTransport();engine.transport.json=initial.json
    try:
        async with category_api(engine) as api:
            registered=await plan(api,paths=(PROMOTION_CHILD_PATH,));queue_id=registered["categories"][0]["queue_id"]
            if resumed:
                row=engine.catalog_queue.get(queue_id)
                await submit(api,requests=7,queue_id=queue_id,expected_last_attempt=row["last_attempt"])
            before=engine.catalog_queue.get(queue_id)
            prices=observed_prices(engine)
            changed=PromotionQueueTransport(wrong_ids=fault=="ids",filter_total=46 if fault=="filter_total" else 45,
                                            listing_total=46 if fault=="listing_total" else 45)
            engine.transport.json=changed.json
            result=await submit(api,requests=8 if resumed else 7,queue_id=queue_id,
                                expected_last_attempt=before["last_attempt"])
            assert result["pages_read"]==0
            assert result["status"]==("globus_promotion_filters_unverified" if fault=="ids" else "globus_promotion_total_changed")
            after=engine.catalog_queue.get(queue_id)
            for field in ("seen_ids","next_offset","globus_generation","total_index_hits"):
                assert after["state"].get(field)==before["state"].get(field)
            assert observed_prices(engine)==prices
            assert changed.filter_reads==1
            if fault=="ids":assert changed.list_pages==[]
    finally:await engine.transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_after",[False,True])
async def test_new_consistent_promotion_total_restarts_only_after_final_store_readback(tmp_path,wrong_after):
    engine=Engine(tmp_path);engine.transport.json=PromotionQueueTransport().json
    try:
        async with category_api(engine) as api:
            registered=await plan(api,paths=(PROMOTION_CHILD_PATH,));queue_id=registered["categories"][0]["queue_id"]
            row=engine.catalog_queue.get(queue_id)
            await submit(api,requests=7,queue_id=queue_id,expected_last_attempt=row["last_attempt"])
            before=engine.catalog_queue.get(queue_id);prices=observed_prices(engine)
            revision=PromotionQueueTransport(total=46,wrong_after=wrong_after);engine.transport.json=revision.json
            result=await submit(api,requests=8,queue_id=queue_id,expected_last_attempt=before["last_attempt"])
            assert revision.filter_reads==1 and revision.list_pages==[1]
            after=engine.catalog_queue.get(queue_id)
            if wrong_after:
                assert result["status"]=="context_changed"
                assert after["state"]["next_offset"]==40
                assert after["state"]["globus_generation"]==before["state"]["globus_generation"]
            else:
                assert result["status"]=="index_restarted" and result["pages_read"]==0
                assert after["state"]["next_offset"]==0 and after["state"]["seen_ids"]==[]
                assert after["state"]["globus_generation"]!=before["state"]["globus_generation"]
            assert observed_prices(engine)==prices
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_changed_terminal_selector_gets_a_new_cursor_without_old_menu_coverage(tmp_path):
    engine=Engine(tmp_path);engine.transport.json=PromotionQueueTransport().json
    try:
        async with category_api(engine) as api:
            first=await plan(api,paths=(PROMOTION_CHILD_PATH,));old_id=first["categories"][0]["queue_id"]
            row=engine.catalog_queue.get(old_id)
            await submit(api,requests=7,queue_id=old_id,expected_last_attempt=row["last_attempt"])
            previous = await progress(api)
            [history] = previous["passes"]
            assert previous["globus_menu"]["category_passes"] == [history]
            engine.transport.json=PromotionQueueTransport(group_children=True).json
            second=await plan(api,paths=(PROMOTION_CHILD_PATH,));new_id=second["categories"][0]["queue_id"]
            assert new_id!=old_id
            assert engine.catalog_queue.get(old_id)["state"]["globus_in_menu"] is False
            assert engine.catalog_queue.get(new_id)["state"]["globus_category"]["category_ids"]==[22]
            ledger = await progress(api)
            [saved] = ledger["passes"]
            assert saved["published_category"] == history["published_category"]
            assert saved["catalog_field_coverage"] == history["catalog_field_coverage"]
            assert saved["last_observed_at"] == history["last_observed_at"]
            menu = ledger["globus_menu"]
            assert menu["unique_catalog_skus_observed"] == 0
            assert menu["ordinary_sections"] == {"completed": 0, "total": 1}
            assert menu["category_passes"] == []
    finally:await engine.transport.close()


@pytest.mark.asyncio
async def test_globus_menu_passes_require_current_branch_generation_and_prefix(tmp_path):
    engine = Engine(tmp_path)
    engine.transport.json = GlobusQueueTransport(total=1).json
    try:
        async with category_api(engine) as api:
            registration = await plan(api)
            queue_id = registration["categories"][0]["queue_id"]
            await submit(api, requests=6, queue_id=queue_id)
            [current] = (await progress(api))["passes"]
            wrong_contexts = [
                {**current, "store": {**current["store"], "id": "5102"}},
                {**current, "store": {**current["store"], "address": "Москва, Другая улица, 9"}},
                {**current, "store": {**current["store"], "latitude": 55.9}},
                {**current, "channel": "delivery_catalog"},
                {**current, "scope": "search_results"},
                {**current, "published_category": {**current["published_category"], "generation": "0" * 32}},
                {**current, "unique_products_read": 0},
            ]
            queue = engine.catalog_queue
            menu = queue.globus_menu_progress(STORE_ID, passes=[*wrong_contexts, current])
            assert menu["category_passes"] == [current]
            assert menu["ordinary_sections"] == {"completed": 1, "total": 1}
            assert not menu["full_assortment_verified"]
            assert queue.globus_menu_progress(STORE_ID, passes=[])["category_passes"] == []
            assert "category_passes" not in queue.globus_menu_progress(STORE_ID)
    finally:
        await engine.transport.close()


def test_globus_hierarchy_compares_direct_and_terminal_sections_without_substituting_a_sku_variant():
    from grocery.globus_hierarchy import SectionObservation, hierarchy_progress

    def section(id, ancestors, children, scope='category_path'):
        return {'id': id, 'title': str(id), 'parent_ids': ancestors, 'child_rows': children, 'read_scope': scope}

    entries = [section(1, [], 2), section(2, [1], 2), section(3, [1], 0),
               section(4, [1, 2], 0), section(5, [1, 2], 0), section(20, [], 0, 'promotion_group')]
    single = ('100_ST', 'пирог 90 г', '/products/pie-100_ST/')
    double = ('100_C00', 'пирог 2×90 г', '/products/pie-100_C00/')
    different = ('100_ST', 'пирог 100 г', '/products/pie-100_ST/')
    baguette = ('200_ST', 'багет 140 г', '/products/baguette-200_ST/')
    by_section = {1:{single, double, baguette}, 2:{single, double}, 3:{baguette},
                  4:{single}, 5:{different}, 20:{single, double}}
    evidence = {section_id: SectionObservation(frozenset(item[0] for item in variants),
                                               frozenset(variants), section_id)
                for section_id,variants in by_section.items()}

    root, inner = hierarchy_progress(entries,evidence)
    assert root['direct_sections']['category_ids'] == [2,3]
    assert root['direct_sections']['parent_only_count'] == 0
    assert root['terminal_sections']['category_ids'] == [4,5,3]
    assert root['terminal_sections']['parent_only_count'] == 1
    assert root['terminal_sections']['parent_only_sku_sample'] == ['100_C00']
    assert root['terminal_sections']['children_only_sku_sample'] == ['100_ST']
    assert root['terminal_sections']['last_pass_completed_at'] == 5
    root_skus = root['published_sku_reconciliation']['terminal_sections']
    assert root_skus['parent_only_sku_sample'] == ['100_C00']
    assert root_skus['children_only_count'] == 0
    assert root_skus['overlapping_memberships'] == 1
    assert inner['parent_id'] == 2 and not root['single_retailer_revision_verified']

    only_direct, = hierarchy_progress(entries, {key:value for key,value in evidence.items() if key != 5})
    assert 'direct_sections' in only_direct and 'terminal_sections' not in only_direct
    incomplete_root, = hierarchy_progress(entries[:-2], evidence)
    assert 'terminal_sections' not in incomplete_root

    evidence[2] = SectionObservation(evidence[2].ids, frozenset({single}), 2)
    root, inner = hierarchy_progress(entries, evidence)
    assert 'direct_sections' not in root and 'terminal_sections' in root
    direct_skus = root['published_sku_reconciliation']['direct_sections']
    assert direct_skus['unique_skus'] == 3
    assert direct_skus['parent_only_count'] == direct_skus['children_only_count'] == 0
    assert direct_skus['parent_unresolved_variant_count'] == 0
    assert direct_skus['children_unresolved_variant_count'] == 1
    assert 'terminal_sections' not in inner
    assert inner['published_sku_reconciliation']['terminal_sections']['parent_unresolved_variant_count'] == 1
