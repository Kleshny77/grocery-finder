from fastapi.testclient import TestClient

from grocery.server import app


def test_local_api_validation_and_browser_boundaries():
    # No live retailer calls are made here.
    with TestClient(app) as c:
        assert c.get("/health").json()["read_only"] is True
        assert c.get("/").status_code == 200
        assert c.post("/api/search", json={"query": "x"}).status_code == 422
        assert c.post("/api/search", json={"query": "творог", "location": {"radius_m": -1}}).status_code == 422
        assert c.post("/api/search", json={"query": "творог", "sources": ["imaginary"]}).status_code == 422
        assert c.post("/api/login/not-a-store").status_code == 404
        assert c.post("/api/search", json={"query": "творог"}, headers={"Origin": "https://untrusted.example"}).status_code == 403
        assert c.get("/health", headers={"Host": "untrusted.example"}).status_code == 400
