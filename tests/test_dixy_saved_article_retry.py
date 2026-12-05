from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
import json
import sqlite3
import time
from urllib.parse import parse_qs

import httpx
import pytest

from grocery import dixy as dixy_provider
from grocery.budget import BudgetClient
from grocery.catalog_progress import CatalogProgress
from grocery.dixy import Dixy
from grocery.engine import Engine
from grocery.models import SearchRequest, Store
from tests.test_dixy_catalog import ADDRESS, row as store_card
from tests.test_dixy_detail_fields import FRONT, nutrition_block
from tests.test_globus_queue import submit
from tests.test_magnolia_category import category_api


STORE_ID = "1"
LOCATION = {"address": ADDRESS, "latitude": 55.8084, "longitude": 37.7601, "radius_m": 100}


class DixyIndexFixture:
    def __init__(self, monkeypatch):
        self.index_articles = ["100", "101"]
        self.index_titles = {}
        self.articles_without_card = {"100"}
        self.article_http_status = {}
        self.card_overrides = {}
        self.index_reads = []
        self.article_reads = []
        monkeypatch.setattr(Dixy, "_client", lambda _: BudgetClient(
            base_url="https://dixy.ru", transport=httpx.MockTransport(self.response),
        ))

    def response(self, request):
        if request.url.host == "sort.diginetica.net":
            offset, limit = (int(request.url.params[name]) for name in ("offset", "size"))
            self.index_reads.append((offset, limit))
            articles = self.index_articles[offset:offset + limit]
            return httpx.Response(200, json={
                "products": [{"id": sku, "name": self.index_titles.get(sku, store_card(int(sku))["title"])}
                             for sku in articles],
                "totalHits": len(self.index_articles),
            })
        assert request.url.host == "dixy.ru"
        if request.url.path == "/":
            return httpx.Response(200)
        if request.url.path == "/ajax/stores-json.php":
            return httpx.Response(200, json=[])
        if request.url.path == "/ajax/ajax.php":
            body = parse_qs(request.content.decode())
            if body["action"] == ["getSelfPoints"]:
                return httpx.Response(200, json=[{
                    "id": STORE_ID,
                    "geometry": {"coordinates": [LOCATION["latitude"], LOCATION["longitude"]]},
                    "properties": {"balloonContentBody": ADDRESS},
                }])
            assert body["action"] == ["saveStore"] and body["store_id"] == [STORE_ID]
            assert "cookie" not in request.headers
            return httpx.Response(200, headers={"Set-Cookie": "selected=1; Path=/"})
        assert request.url.path == "/ajax/json.php" and request.headers["cookie"] == "selected=1"
        article = request.url.params["searchQuery"]
        self.article_reads.append(article)
        if status := self.article_http_status.get(article):
            return httpx.Response(status)
        if article in self.articles_without_card:
            return httpx.Response(200, json={"products": []})
        card = store_card(int(article)) | self.card_overrides.get(article, {})
        return httpx.Response(200, json={"products": [card]})


@asynccontextmanager
async def local_dixy(runtime):
    engine = Engine(runtime)
    try:
        async with category_api(engine) as api:
            yield engine, api
    finally:
        await engine.transport.close()


def dixy_search():
    return SearchRequest(query="творог", sources=["dixy"], per_source_limit=10, location=LOCATION)


async def retry(api, saved, requests=12):
    return await submit(api, requests=requests, queue_id=saved["id"],
                        expected_last_attempt=saved["last_attempt"], retry_prices=True)


@pytest.mark.asyncio
async def test_partial_dixy_pass_rechecks_exact_article_without_advancing_the_index(tmp_path, monkeypatch):
    from grocery import catalog_queue

    fixture = DixyIndexFixture(monkeypatch)
    fixture.index_articles = [str(sku) for sku in range(100,111)]
    async with local_dixy(tmp_path) as (engine, api):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        assert saved['status']=='pending' and saved['state']['next_offset']==10
        assert saved['unresolved_ids']==['100']
        due = catalog_queue.scheduled_at(saved,{},retry_prices=True)
        assert due > time.time()
        fixture.index_reads.clear()
        fixture.article_reads.clear()
        delayed = await retry(api,saved)
        assert delayed['status']=='backoff' and not fixture.index_reads and not fixture.article_reads

        monkeypatch.setattr(catalog_queue,'CURSOR_FAILURE_COOLDOWN',0)
        fixture.articles_without_card.clear()
        recovered = await retry(api,saved)
        assert recovered['retry_kind']=='saved_articles' and recovered['confirmed']==1
        assert fixture.article_reads==['100'] and not fixture.index_reads
        current = engine.catalog_queue.get(saved['id'])
        assert current['state']==saved['state'] and current['last_attempt']==saved['last_attempt']
        assert current['status']=='pending' and not current['unresolved_ids']
        observed, = CatalogProgress(tmp_path).rows()
        assert observed['unique_products_read']==10 and observed['next_offset']==10
        assert observed['catalog_field_coverage']['price']['confirmed']==10


@pytest.mark.asyncio
@pytest.mark.parametrize('same_variant', [True, False])
async def test_expired_address_price_enters_the_saved_article_queue(tmp_path, monkeypatch, same_variant):
    import grocery.background_maintenance as maintenance
    from grocery.models import Location

    monkeypatch.setattr(maintenance,'location_for',lambda: Location.model_validate(LOCATION))
    fixture = DixyIndexFixture(monkeypatch)
    fixture.index_articles = ['100']
    fixture.articles_without_card.clear()
    async with local_dixy(tmp_path) as (engine, _):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        assert saved['status']=='complete' and not saved['unresolved_ids']
        before, = CatalogProgress(tmp_path).rows()
        branch = engine.coverage_journal.data['branches']['dixy:'+STORE_ID]
        quote = branch['last_price_example']
        assert quote['id']==store_card(100)['id'] and quote['price_rub']==79.99
        quote['price_valid_until'] = '2000-01-01T00:00:00+00:00'
        other = branch | {'store':branch['store'] | {'address':'Москва, Другая улица, 9'}}
        assert engine.catalog_queue.enqueue_dixy_price_refresh(other) is None
        monkeypatch.setattr(maintenance,'load_journal',lambda _: {'branches':{'dixy:'+STORE_ID:branch}})

        def registry_only(request):
            assert request.method=='GET' and request.url.path=='/api/coverage'
            return httpx.Response(200,json={'stores':[],'mandatory_progress':{'closed_exclusions':[]}})

        with httpx.Client(base_url='http://testserver',transport=httpx.MockTransport(registry_only)) as client:
            # Start twice with no saved scheduler state to simulate a crash after the SQLite write.
            for _ in range(2):
                background = {}
                maintenance.refresh_branch(tmp_path,client,background,None)
                assert background['last_branch_refresh']['queue_id']==saved['id']
                assert 'active_branch_refresh' not in background
        queued = engine.catalog_queue.get(saved['id'])
        assert queued['unresolved_reasons']=={'100':'price_expired'}
        assert queued['last_attempt']==saved['last_attempt']
        attempt = maintenance.prepare_catalog_attempt(tmp_path,{})
        assert attempt['request']['queue_id']==saved['id'] and attempt['request']['retry_prices']

    fixture.index_reads.clear()
    fixture.article_reads.clear()
    fixture.card_overrides['100'] = {'priceSimple':'83.99'}
    if not same_variant:
        fixture.card_overrides['100']['id'] = '90100'
    body = {'queue_id':saved['id'],'expected_last_attempt':saved['last_attempt'],'retry_prices':True,
            'budget_seconds':25,'max_requests':6}
    headers = {'Idempotency-Key':'dixy-saved-price-expiry-fixture'}
    async with local_dixy(tmp_path) as (engine, api):
        first = (await api.post('/api/catalog-queue/continue',json=body,headers=headers)).raise_for_status().json()
        result = first
        while result['status']=='running':
            result = (await api.get('/api/catalog-queue/jobs/'+first['job_id'])).raise_for_status().json()
        repeated = (await api.post('/api/catalog-queue/continue',json=body,headers=headers)).raise_for_status().json()
        assert repeated['job_id']==first['job_id']
        assert (result['retry_kind'],result['checked'],result['confirmed'])==('saved_articles',1,int(same_variant))
        assert fixture.article_reads==['100'] and not fixture.index_reads
        assert engine.catalog_queue.enqueue_dixy_price_refresh(branch)==saved['id']
        engine.catalog_queue.project_observations()
        again = engine.catalog_queue.get(saved['id'])
        assert again['state']==saved['state'] and again['last_attempt']==saved['last_attempt']
        assert again['unresolved_reasons']==({} if same_variant else {'100':'variant_mismatch'})
        after, = CatalogProgress(tmp_path).rows()
        for field in ('unique_products_read','pages','total','last_attempt_at'):
            assert after[field]==before[field]
        dated = engine.coverage_journal.data['branches']['dixy:'+STORE_ID]['last_price_example']
        assert dated['id']==quote['id'] and dated['price_rub']==(83.99 if same_variant else 79.99)
        assert (dated['observed_at']==quote['observed_at']) is (not same_variant)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_price_found", [True, False], ids=["first_has_price", "first_still_unpriced"])
async def test_dixy_retries_retained_articles_after_index_rotation_and_budget_stop(tmp_path, monkeypatch,
                                                                                   first_price_found):
    fixture = DixyIndexFixture(monkeypatch)
    fixture.index_articles = ["100", "101", "102"]
    fixture.articles_without_card = {"100", "101"}
    async with local_dixy(tmp_path) as (engine, _):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        assert saved["status"] == "complete" and saved["unresolved_ids"] == ["100", "101"]
        anchors = saved["dixy_retry_anchors"]
        assert anchors == {
            sku: {"id": sku, "name": store_card(int(sku))["title"],
                  "index_observed_at": saved["state"]["index_observed_at"]}
            for sku in ("100", "101")
        }
        before, = CatalogProgress(tmp_path).rows()
        assert before["sku_price_observations"]["with_saved_price_evidence"] == 1

    fixture.index_articles = ["102"]
    fixture.articles_without_card = set() if first_price_found else {"100"}
    fixture.index_reads.clear()
    fixture.article_reads.clear()
    async with local_dixy(tmp_path) as (engine, api):
        first = await retry(api, saved, requests=6)
        assert (first["retry_kind"], first["checked"], first["confirmed"], first["remaining"]) == (
            "saved_articles", 1, int(first_price_found), 2 - int(first_price_found),
        )
        partial = engine.catalog_queue.get(saved["id"])
        assert partial["unresolved_ids"] == (["101"] if first_price_found else ["100", "101"])
        assert partial["dixy_retry_anchors"] == {sku: anchors[sku] for sku in partial["unresolved_ids"]}

        second = await retry(api, partial, requests=6)
        assert (second["retry_kind"], second["checked"], second["confirmed"], second["remaining"]) == (
            "saved_articles", 1, 1, int(not first_price_found),
        )
        assert fixture.article_reads == ["100", "101"] and not fixture.index_reads
        assert first["request_budget"]["used"] == second["request_budget"]["used"] == 6
        current = engine.catalog_queue.get(saved["id"])
        assert current["state"] == saved["state"]
        assert current["last_attempt"] == saved["last_attempt"]
        assert current["unresolved_ids"] == ([] if first_price_found else ["100"])
        assert current["unresolved_reasons"] == ({} if first_price_found else {"100": "empty_article_response"})
        assert current.get("dixy_retry_anchors", {}) == {sku: anchors[sku] for sku in current["unresolved_ids"]}
        after, = CatalogProgress(tmp_path).rows()
        assert after["sku_price_observations"] == {"with_saved_price_evidence": 2 + int(first_price_found),
                                                   "without_saved_price_evidence": int(not first_price_found)}
        assert after.get("unresolved_price_reasons", {}) == (
            {} if first_price_found else {"empty_article_response":1})
        for field in ("unique_products_read", "pages", "total", "scope", "last_observed_at", "last_attempt_at"):
            assert after[field] == before[field]
        assert after["full_assortment_verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("changes", "reason"), [
    ({"title": "Творог марка 100 500г"}, "variant_mismatch"),
    ({"store": {"storeAddress": "Москва, Контрольная улица, д. 99"}}, "store_context_unverified"),
])
async def test_dixy_saved_article_rejects_another_package_or_address(tmp_path, monkeypatch, changes, reason):
    fixture = DixyIndexFixture(monkeypatch)
    async with local_dixy(tmp_path) as (engine, api):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        assert saved["unresolved_ids"] == ["100"]
        fixture.index_articles = ["101"]
        fixture.articles_without_card.clear()
        fixture.card_overrides["100"] = changes
        fixture.index_reads.clear()
        fixture.article_reads.clear()

        result = await retry(api, saved)
        assert (result["retry_kind"], result["checked"], result["confirmed"], result["remaining"]) == (
            "saved_articles", 1, 0, 1,
        )
        assert fixture.article_reads == ["100"] and not fixture.index_reads
        assert result["reasons"] == {reason: 1}
        current = engine.catalog_queue.get(saved["id"])
        assert current["dixy_retry_anchors"] == saved["dixy_retry_anchors"]
        assert current["unresolved_ids"] == ["100"]
        after, = CatalogProgress(tmp_path).rows()
        assert after["sku_price_observations"]["with_saved_price_evidence"] == 1
        assert CatalogProgress(tmp_path).dixy_card_retries(STORE_ID) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_pass", [False, True])
async def test_dixy_retry_persists_unpriced_address_card_on_replay(tmp_path, monkeypatch, replace_pass):
    fixture = DixyIndexFixture(monkeypatch)
    async with local_dixy(tmp_path) as (engine, api):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        assert saved["unresolved_ids"] == ["100"]
        ledger = CatalogProgress(tmp_path)
        before, = ledger.rows()
        fixture.articles_without_card.clear()
        fixture.card_overrides["100"] = {"hidePrice": True, "xml_id": "100", "section_id": "39",
                                         "renderedProps": nutrition_block(), "src": FRONT}

        def interrupted_projection(*args, **kwargs):
            raise sqlite3.OperationalError("interruption before applying card")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(CatalogProgress, "record_price_evidence", interrupted_projection)
            result = await retry(api, saved)
        assert (result["addressed_cards"], result["confirmed"], result["remaining"]) == (1, 0, 1)
        assert result["reasons"] == {"price_hidden": 1}
        assert "search_id" not in result
        batch, = engine.catalog_queue.batches(pending="depth")
        card = batch["depth"]["sku_card_observations"]["100"]
        observed = card["observed_at"]
        assert card["category_id"] == "39"
        assert batch["depth"]["sku_prices"] == {} and batch["offers"] == []
        assert ledger.dixy_card_retries(STORE_ID) == []
        current = engine.catalog_queue.get(saved["id"])
        assert current["last_attempt"] == saved["last_attempt"]
        assert current["unresolved_ids"] == ["100"]

        if replace_pass:
            state = saved["state"]
            ledger.record("dixy", state["store"], "dixy_http_store", state["query"],
                          scope=state["scope"], ids=["100", "102"], offset=0, total=2, complete=True)
            before, = ledger.rows()
        engine.catalog_queue.project_depth()
        engine.catalog_queue.project_depth()
        response = (await api.get("/api/catalog-progress", params={"dixy_store_id": STORE_ID})).raise_for_status().json()
        archive, = response["dixy_card_retries"]
        assert (archive["channel"], archive["observed_articles"], archive["last_card_at"]) == (
            "dixy_http_store", 1, observed,
        )
        assert response["dixy_price_retries"] == []
        assert engine.catalog_queue.batches(pending="depth") == []
        after, = response["passes"]
        branch, = response["dixy_branch_coverage"]
        for field in ("unique_products_read", "pages", "total", "last_observed_at", "last_attempt_at"):
            assert after[field] == before[field]
        assert after.get("sku_price_observations") == before.get("sku_price_observations")
        if replace_pass:
            assert branch["published_categories"] == []
            assert "dixy_card_observations" not in after
            assert after["catalog_field_coverage"] == before["catalog_field_coverage"]
        else:
            fields = after["catalog_field_coverage"]
            category, = branch["published_categories"]
            assert category["category_id"] == "39"
            assert category["catalog_field_coverage"]["price"] == {"confirmed": 0, "total": 1}
            assert after["unresolved_price_reasons"] == {"price_hidden": 1}
            assert fields["exact_name"] == {"confirmed": 2, "total": 2}
            assert fields["price"] == {"confirmed": 1, "total": 2}
            assert fields["nutrition"]["bases"] == {"100g": 1, "100ml": 0}
            assert fields["working_photo"]["confirmed"] == fields["availability"]["confirmed"] == 0
            assert after["dixy_card_observations"] == {
                "exact_cards": 2, "website_buyable": 2, "website_not_buyable": 0, "website_buyability_unknown": 0,
                "with_order_step": 0, "with_complete_nutrition": 1, "with_photo_candidate": 1,
                "physical_stock_verified": False,
            }


@pytest.mark.asyncio
async def test_dixy_saved_article_502_does_not_block_the_next_article(tmp_path, monkeypatch):
    fixture = DixyIndexFixture(monkeypatch)
    fixture.articles_without_card = {"100", "101"}
    async with local_dixy(tmp_path) as (engine, api):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        assert saved["unresolved_ids"] == ["100", "101"]
        fixture.index_articles = []
        fixture.articles_without_card.clear()
        fixture.article_http_status["100"] = 502
        fixture.index_reads.clear()
        fixture.article_reads.clear()

        stopped = await retry(api, saved)
        assert stopped["status"] == "price_retry_paused" and stopped["retry_kind"] == "saved_articles"
        assert stopped["read_failure"] == {"stage": "article", "code": "temporary", "http_status": 502,
                                            "article_id": "100"}
        assert stopped["checked"] == stopped["confirmed"] == 0
        paused = engine.catalog_queue.get(saved["id"])
        assert paused["unresolved_ids"] == ["100", "101"]
        assert paused["dixy_retry_anchors"] == saved["dixy_retry_anchors"]
        assert fixture.article_reads == ["100"] and not fixture.index_reads

        next_article = await retry(api, paused)
        assert (next_article["retry_kind"], next_article["checked"], next_article["confirmed"],
                next_article["remaining"]) == ("saved_articles", 1, 1, 1)
        assert fixture.article_reads == ["100", "101"] and not fixture.index_reads
        assert engine.catalog_queue.get(saved["id"])["unresolved_ids"] == ["100"]


@pytest.mark.asyncio
async def test_dixy_index_recheck_cannot_replace_the_original_package_price(tmp_path, monkeypatch):
    clock = [int(time.time()) - 12 * 3600]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(dixy_provider, "now", lambda: datetime.fromtimestamp(clock[0], timezone.utc).isoformat())
    fixture = DixyIndexFixture(monkeypatch)
    async with local_dixy(tmp_path) as (engine, api):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        original_anchor = saved["dixy_retry_anchors"]["100"]
        assert saved["unresolved_ids"] == ["100"]
        fixture.articles_without_card.clear()
        fixture.index_titles["100"] = "Творог марка 100 500г"
        fixture.card_overrides["100"] = {"title": fixture.index_titles["100"], "priceSimple": "59.99"}
        fixture.index_reads.clear()
        fixture.article_reads.clear()

        clock[0] += 1
        mismatch = await retry(api, saved)
        assert (mismatch["retry_kind"], mismatch["confirmed"], mismatch["reasons"]) == (
            "saved_articles", 0, {"variant_mismatch": 1},
        )
        assert fixture.article_reads == ["100"] and not fixture.index_reads

        clock[0] += 1
        changed = await retry(api, engine.catalog_queue.get(saved["id"]))
        assert (changed["retry_kind"], changed["checked"], changed["confirmed"], changed["remaining"]) == (
            "network_index", 1, 0, 1,
        )
        assert changed["reasons"] == {"variant_mismatch": 1}
        assert fixture.index_reads == [(0, 10)] and fixture.article_reads == ["100", "100"]
        unchanged = engine.catalog_queue.get(saved["id"])
        assert unchanged["dixy_retry_anchors"]["100"] == original_anchor
        assert unchanged["unresolved_ids"] == ["100"]
        ledger = CatalogProgress(tmp_path)
        after_change, = ledger.rows()
        assert after_change["sku_price_observations"] == {"with_saved_price_evidence": 1,
                                                          "without_saved_price_evidence": 1}
        assert ledger.dixy_price_retries(STORE_ID) == []

        clock[0] = changed["retry_after"] + 1
        fixture.index_titles.clear()
        fixture.card_overrides["100"] = {"priceSimple": "89.99"}
        recovered = await retry(api, unchanged)
        assert (recovered["retry_kind"], recovered["confirmed"], recovered["remaining"]) == ("network_index", 1, 0)
        assert fixture.index_reads == [(0, 10), (0, 10)] and fixture.article_reads == ["100", "100", "100"]
        with closing(sqlite3.connect(ledger.path)) as db:
            article, data = db.execute("SELECT sku,data FROM dixy_address_price_retries").fetchone()
        assert article == "100"
        assert json.loads(data)["name"] == original_anchor["name"] and json.loads(data)["price_rub"] == 89.99
        assert not engine.catalog_queue.get(saved["id"])["unresolved_ids"]


@pytest.mark.asyncio
async def test_dixy_legacy_unresolved_articles_keep_bounded_index_fallback(tmp_path, monkeypatch):
    fixture = DixyIndexFixture(monkeypatch)
    fixture.index_articles = ["101"]
    fixture.articles_without_card.clear()
    async with local_dixy(tmp_path) as (engine, api):
        request = dixy_search()
        store = Store(id=STORE_ID, name="Дикси", address=ADDRESS,
                      latitude=LOCATION["latitude"], longitude=LOCATION["longitude"])
        legacy = engine.catalog_queue.record(request, {
            "source": "dixy", "store": store.model_dump(), "sales_channel": "dixy_http_store",
            "query": request.query, "offset": 0, "next_offset": None, "limit": 10, "total_index_hits": 1,
            "product_ids": ["100"], "unresolved_product_ids": ["100"],
        })
        assert not legacy.get("dixy_retry_anchors")
        result = await retry(api, legacy)
        assert (result["retry_kind"], result["checked"], result["confirmed"], result["remaining"]) == (
            "network_index", 0, 0, 1,
        )
        assert fixture.index_reads == [(0, 10)] and not fixture.article_reads
        assert engine.catalog_queue.get(legacy["id"])["unresolved_ids"] == ["100"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "stage"), [("/ajax/json.php","article"),("/ajax/stores-json.php","store_map")])
async def test_dixy_saved_article_retains_publisher_pause_after_reopen(tmp_path, monkeypatch, path, stage):
    fixture = DixyIndexFixture(monkeypatch)
    async with local_dixy(tmp_path) as (engine, api):
        await engine.search(dixy_search())
        saved, = engine.catalog_queue.rows()
        respond = fixture.response
        store_requests = len(fixture.article_reads)

        def limited(request):
            if request.url.path == path:
                return httpx.Response(429, headers={"Retry-After":"3600"})
            return respond(request)

        fixture.response = limited
        started = time.time()
        paused = await retry(api, saved, requests=6)
        assert paused["status"] == "price_retry_paused" and paused["stop_reason"] == "rate_limited"
        assert paused["read_failure"]["stage"] == stage and paused["checked"] == 0
        assert len(fixture.article_reads) == store_requests
        until = paused["retry_after"]
        assert until >= started + 3600
        assert engine.catalog_queue.source_retry_after("dixy") == until
    async with local_dixy(tmp_path) as (engine, api):
        blocked = await retry(api, saved, requests=6)
        assert blocked["status"] == "backoff" and blocked["retry_after"] == until
        assert blocked["request_budget"]["used"] == 0


@pytest.mark.asyncio
async def test_dixy_retains_branch_price_outside_the_new_index_pass(tmp_path, monkeypatch):
    fixture = DixyIndexFixture(monkeypatch)
    request = dixy_search()
    async with local_dixy(tmp_path) as (engine, api):
        await engine.search(request)
        original, = engine.catalog_queue.rows()
        assert original["unresolved_ids"] == ["100"]

        fixture.index_articles = ["101"]
        engine.catalog_queue.restart_offset_index(request, original["state"])
        fresh = await submit(api, requests=7, queue_id=original["id"])
        assert fresh["continuation"]["cursor"]["next_offset"] is None
        current = engine.catalog_queue.get(original["id"])
        assert current["seen_ids"] == ["101"] and current["unresolved_ids"] == ["100"]
        assert current["dixy_retry_anchors"] == original["dixy_retry_anchors"]
        ledger = CatalogProgress(tmp_path)
        with closing(sqlite3.connect(ledger.path)) as db:
            before, = db.execute("SELECT data FROM passes").fetchone()
        pass_before = json.loads(before)
        assert pass_before["ids"] == ["101"] and pass_before["total"] == 1
        assert set(pass_before["sku_prices"]) == {"101"}

        fixture.index_reads.clear()
        fixture.article_reads.clear()
        fixture.articles_without_card.clear()
        fixture.card_overrides["100"] = {"priceSimple": "89.99"}
        recovered = await retry(api, current, requests=6)
        assert (recovered["retry_kind"], recovered["confirmed"], recovered["remaining"]) == ("saved_articles", 1, 0)
        assert fixture.article_reads == ["100"] and not fixture.index_reads
        with closing(sqlite3.connect(ledger.path)) as db:
            still_current, = db.execute("SELECT data FROM passes").fetchone()
            article, data = db.execute("SELECT sku,data FROM dixy_address_price_retries").fetchone()
        assert json.loads(still_current) == pass_before
        assert article == "100" and json.loads(data)["price_rub"] == 89.99
        result = (await api.get("/api/catalog-progress", params={"dixy_store_id": STORE_ID})).raise_for_status().json()
        branch_prices, = result["dixy_price_retries"]
        assert branch_prices["channel"] == "dixy_http_store" and branch_prices["confirmed_articles"] == 1
        assert branch_prices["last_price_at"] == json.loads(data)["observed_at"]
        assert not engine.catalog_queue.get(original["id"])["unresolved_ids"]
