from datetime import datetime, timezone
from contextlib import asynccontextmanager

from fastapi.testclient import TestClient

from grocery import server
from grocery.engine import Engine
from grocery.models import SearchRequest, SourceResult


def observation():
    return {"source": "ozon_fresh", "query": "творог",
            "selected_address": "Москва, Амурская ул., 1А к3",
            "page_url": "https://www.ozon.ru/search/?text=творог&miniapp=supermarket",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "fulfillment_evidence": "Курьером Ozon Fresh; выбран дом 1А к3",
            "products": [{"id": "test-123", "name": "Творог 5%, 200 г",
                "url": "https://www.ozon.ru/product/test-123/", "price_rub": 78,
                "amount": 200, "amount_unit": "g", "available": True,
                "availability_evidence": "Кнопка добавления с доставкой через 30 мин"}]}


def test_api_browser_supplement_preserves_search_and_rejects_private_fields(tmp_path, monkeypatch):
    engine = Engine(tmp_path)
    monkeypatch.setattr(server, "engine", engine)
    @asynccontextmanager
    async def local_lifespan(app):
        yield
        await engine.transport.close()
    # This REST-only test does not restart the one-shot MCP session manager.
    monkeypatch.setattr(server.app.router, "lifespan_context", local_lifespan)
    req = SearchRequest(query="творог", sources=["ozon_fresh"])
    search_id = engine._save_snapshot(req, [SourceResult(source="ozon_fresh", status="network_blocked")])
    route = f"/api/search/{search_id}/browser-results"
    with TestClient(server.app) as client:
        private = observation() | {"account_token": "DO-NOT-ECHO-THIS"}
        failed = client.post(route, json=private)
        assert failed.status_code == 422
        assert "DO-NOT-ECHO-THIS" not in failed.text
        assert client.post(route, content="{invalid").status_code == 422
        assert client.post(route, content=b"x" * 256001).status_code == 413
        result = client.post(route, json=observation())
        assert result.status_code == 200
        payload = result.json()
        assert payload["search_id"] == search_id
        assert payload["group_counts"]["delivery_confirmed"] == 1
        assert payload["freshness"]["browser_supplement_applied"] is True
        source = next(row for row in payload["sources"] if row["id"] == "ozon_fresh")
        assert source["read_method"] == "agent_browser"
        assert source["confirmed_delivery_offer_count"] == 1
        assert payload["winners"]["price"]["kg"]["delivery_fee_rub"] is None
        reread = client.get(f"/api/search/{search_id}").json()
        assert reread["group_counts"] == payload["group_counts"]
        assert reread["winners"]["price"]["kg"]["observed_at"] == payload["winners"]["price"]["kg"]["observed_at"]
        assert client.get("/api/latest-search").json()["search_id"] == search_id
        assert client.get("/api/search/missing").status_code == 404
        assert client.post("/api/search/missing/browser-results", json=observation()).status_code == 422
