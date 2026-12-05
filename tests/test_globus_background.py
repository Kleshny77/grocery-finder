import json
import time

import httpx
import pytest

from grocery import background_maintenance as maintenance
from grocery.catalog_queue import CatalogQueue
from grocery.models import SearchRequest


START = "/api/catalog-queue/continue"
CAPABILITIES = "/api/shopping-capabilities"
JOB_ID = "globus-discovery-job"
POLL = maintenance.JOBS + JOB_ID
LOCATION = {"address": "Москва, Контрольная улица, 9", "latitude": 55.8, "longitude": 37.7, "radius_m": 100}


class NoDealLedger:
    def compare(self, *args, **kwargs):
        pytest.fail("Discovery must not generate price notifications")


@pytest.fixture
def discovery_runtime(tmp_path):
    (tmp_path / "location.json").write_text(json.dumps({"home": LOCATION}), encoding="utf-8")
    return tmp_path


@pytest.fixture
def clock(monkeypatch):
    current = [1_800_000_000]
    monkeypatch.setattr(time, "time", lambda: current[0])
    return current


def discovery_start(request):
    assert request.method == "POST" and request.url.path == START
    body = json.loads(request.content)
    assert body["globus_discovery"] is True and body["idle_only"] is True
    assert body["max_requests"] == 7 and body["budget_seconds"] == 45
    assert "queue_id" not in body and not body.get("retry_prices")
    return request.headers["Idempotency-Key"], body


def running():
    return httpx.Response(200, json={"status": "running", "job_id": JOB_ID})


def supported():
    return httpx.Response(200, json={"catalog_category_queue": {"globus": {"discovery_field": "globus_discovery"}}})


def discovery_client(handle, *, capabilities=None):
    def route(request):
        if request.url.path != CAPABILITIES:
            return handle(request)
        assert request.method == "GET"
        return capabilities(request) if capabilities else supported()

    return httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(route))


def discovered(remaining_due=0):
    return {
        "status": "categories_queued", "store_id": "5017", "scoped_branch_count": 1 + remaining_due,
        "remaining_due": remaining_due, "categories": [{"id": 117}, {"id": 118}],
        "request_budget": {"used": 7, "limit": 7},
    }


def tick(runtime, client):
    state = maintenance.read_status(runtime)
    try:
        maintenance.catalog_tick(runtime, client, state, NoDealLedger())
    finally:
        # The scheduled wrapper persists the tick result even when a response was lost.
        maintenance.save_status(runtime, state)
    return maintenance.read_status(runtime)


def test_globus_discovery_recovers_lost_start_and_poll_without_new_job(discovery_runtime, clock):
    attempts = []
    polls = []
    capability_checks = []

    def capabilities(request):
        checkpoint = maintenance.read_status(discovery_runtime)
        capability_checks.append(request.url.path)
        if len(capability_checks) == 1:
            assert "pending_start" not in checkpoint
        if len(capability_checks) == 2:
            assert checkpoint["pending_start"]["attempt_key"] == attempts[0][0]
            raise httpx.ReadTimeout("Lost capability response during a restart", request=request)
        assert len(capability_checks) <= 3
        return supported()

    def handle(request):
        if request.method == "POST":
            attempts.append(discovery_start(request))
            if len(attempts) == 1:
                raise httpx.ReadTimeout("Server accepted the discovery before losing the response", request=request)
            assert attempts[0] == attempts[1]
            return running()
        assert request.method == "GET" and request.url.path == POLL
        polls.append(request.url.path)
        if len(polls) == 1:
            raise httpx.ReadTimeout("Server lost the poll response after saving the job", request=request)
        return httpx.Response(200, json=discovered())

    with discovery_client(handle, capabilities=capabilities) as client:
        with pytest.raises(httpx.ReadTimeout):
            tick(discovery_runtime, client)
        pending = maintenance.read_status(discovery_runtime)["pending_start"]
        assert pending["kind"] == "globus_discovery"
        assert (pending["attempt_key"], pending["request"]) == attempts[0]

        with pytest.raises(httpx.ReadTimeout):
            tick(discovery_runtime, client)
        assert maintenance.read_status(discovery_runtime)["pending_start"] == pending
        assert len(attempts) == 1 and not polls

        with pytest.raises(httpx.ReadTimeout):
            tick(discovery_runtime, client)
        checkpoint = maintenance.read_status(discovery_runtime)
        assert "pending_start" not in checkpoint
        assert checkpoint["active_job"]["kind"] == "globus_discovery"
        assert checkpoint["active_job"]["job_id"] == JOB_ID

        finished = tick(discovery_runtime, client)
        assert "active_job" not in finished and "pending_start" not in finished
        discovery = finished["globus_discovery"]
        assert discovery["status"] == "categories_queued"
        assert discovery["remaining_due"] == 0 and discovery["categories_queued"] == 2
        assert discovery["request_budget"]["used"] == 7
        assert discovery["next_attempt_at"] == clock[0] + 86400
        assert not finished.get("batches_started")
        assert len(attempts) == len(polls) == 2
        tick(discovery_runtime, client)
        assert len(attempts) == len(polls) == 2
        assert len(capability_checks) == 3


@pytest.mark.parametrize(("http_status", "status"), [(403, "http_forbidden"), (429, "rate_limited")])
def test_globus_discovery_preserves_publisher_retry_after(discovery_runtime, clock, http_status, status):
    deadline = clock[0] + 3600
    attempts = []
    polls = []

    def handle(request):
        if request.method == "POST":
            attempts.append(discovery_start(request))
            return running()
        assert request.method == "GET" and request.url.path == POLL
        polls.append(request.url.path)
        result = {"status": status, "http_status": http_status, "retry_after": deadline}
        return httpx.Response(200, json=result if len(polls) == 1 else discovered())

    with discovery_client(handle) as client:
        paused = tick(discovery_runtime, client)
        assert paused["globus_discovery"]["status"] == status
        assert paused["globus_discovery"]["next_attempt_at"] == deadline
        assert paused["source_paused_until"]["globus"] == deadline
        clock[0] = deadline - 1
        tick(discovery_runtime, client)
        assert len(attempts) == len(polls) == 1

        clock[0] = deadline + 1
        resumed = tick(discovery_runtime, client)
        assert resumed["globus_discovery"]["status"] == "categories_queued"
        assert len(attempts) == len(polls) == 2
        assert attempts[1][0] != attempts[0][0]


@pytest.mark.parametrize("busy_at_start", [True, False], ids=["already_running", "lock_race"])
def test_globus_discovery_keeps_short_retry_when_search_is_busy(discovery_runtime, clock, busy_at_start):
    attempts = []
    busy = {"status": "busy"}

    def handle(request):
        if request.method == "POST":
            attempts.append(discovery_start(request))
            if busy_at_start and len(attempts) == 1:
                return httpx.Response(200, json=busy)
            return running()
        assert request.method == "GET" and request.url.path == POLL
        return httpx.Response(200, json=busy if len(attempts) == 1 else discovered(remaining_due=1))

    with discovery_client(handle) as client:
        paused = tick(discovery_runtime, client)
        deadline = clock[0] + maintenance.INTERVAL_SECONDS
        assert paused["globus_discovery"]["status"] == "busy"
        assert paused["globus_discovery"]["next_attempt_at"] == deadline
        assert "globus" not in paused.get("source_paused_until", {})
        assert "pending_start" not in paused and "active_job" not in paused

        clock[0] = deadline - 1
        tick(discovery_runtime, client)
        assert len(attempts) == 1
        clock[0] = deadline + 1
        resumed = tick(discovery_runtime, client)
        assert resumed["globus_discovery"]["status"] == "categories_queued"
        assert resumed["globus_discovery"]["next_attempt_at"] == clock[0] + maintenance.INTERVAL_SECONDS
        assert len(attempts) == 2


def test_globus_discovery_pauses_failed_branch_and_allows_next_branch(discovery_runtime, clock):
    failure = {'status':'globus_navigation_context_changed','failure_scope':'branch',
               'store_id':'5017','remaining_due':2}
    with discovery_client(lambda request: running() if request.method == 'POST'
                           else httpx.Response(200, json=failure)) as client:
        paused = tick(discovery_runtime,client)
    assert paused['branch_paused_until']['globus:5017'] == clock[0] + maintenance.JOB_FAILURE_COOLDOWN
    assert not paused['source_paused_until']
    assert paused['globus_discovery']['next_attempt_at'] == clock[0] + maintenance.INTERVAL_SECONDS


@pytest.mark.parametrize("http_status", [409, 422])
def test_globus_discovery_rejected_start_uses_its_own_cooldown(discovery_runtime, clock, http_status):
    attempts = []

    def handle(request):
        attempts.append(discovery_start(request))
        return httpx.Response(http_status)

    with discovery_client(handle) as client:
        rejected = tick(discovery_runtime, client)
        assert "pending_start" not in rejected and "active_job" not in rejected
        deadline = clock[0] + maintenance.JOB_FAILURE_COOLDOWN
        assert rejected["globus_discovery"]["next_attempt_at"] == deadline
        assert not rejected.get("cursor_paused_until")
        clock[0] = deadline - 1
        tick(discovery_runtime, client)
        assert len(attempts) == 1


def test_globus_discovery_requires_a_configured_runtime_location(tmp_path, clock):
    assert maintenance.prepare_catalog_attempt(tmp_path, {}) is None


@pytest.mark.parametrize("old_endpoint_status", [200, 404], ids=["unadvertised_field", "no_capability_endpoint"])
def test_old_server_runs_only_ordinary_queue_without_discovery(discovery_runtime, clock, old_endpoint_status):
    request = SearchRequest(query="молоко", sources=["perekrestok"], location=LOCATION)
    ordinary = CatalogQueue(discovery_runtime).record(request, {
        "source": "perekrestok", "sales_channel": "direct", "query": request.query,
        "store": {"id": "test-shop", "name": "Перекрёсток", **LOCATION},
        "offset": 0, "next_offset": 40, "total_index_hits": 80,
    }, pages_read=0)
    calls = []

    def capabilities(request):
        calls.append((request.method, request.url.path))
        checkpoint = maintenance.read_status(discovery_runtime)
        assert "pending_start" not in checkpoint
        return httpx.Response(old_endpoint_status, json={
            "catalog_category_queue": {"globus": {"request_field": "globus_categories"}},
        })

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            body = json.loads(request.content)
            assert request.url.path == START and body["queue_id"] == ordinary["id"]
            assert "globus_discovery" not in body
            return running()
        assert request.method == "GET" and request.url.path == POLL
        return httpx.Response(200, json={"status": "no_next_page"})

    with discovery_client(handle, capabilities=capabilities) as client:
        finished = tick(discovery_runtime, client)
    assert calls == [("GET", CAPABILITIES), ("POST", START), ("GET", POLL)]
    assert finished["globus_discovery"]["status"] == "globus_discovery_unsupported"
    assert finished["last_batch"]["queue_id"] == ordinary["id"]
