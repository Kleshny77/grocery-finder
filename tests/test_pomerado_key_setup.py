import re
import threading
import time

import httpx
import pytest

import pomerado_key_setup as setup


@pytest.mark.parametrize("origin", [None, "null"])
def test_private_local_form_saves_without_origin_but_refuses_forged_requests(tmp_path, monkeypatch, origin):
    private = tmp_path / "private"
    key_file = private / "openai-api-key"
    monkeypatch.setattr(setup, "PRIVATE", private)
    monkeypatch.setattr(setup, "KEY_FILE", key_file)
    real_server = setup.ThreadingHTTPServer
    def server_factory(address, handler):
        server = real_server(("127.0.0.1", 0), handler)
        monkeypatch.setattr(setup, "PORT", server.server_address[1])
        monkeypatch.setattr(setup, "ORIGIN", f"http://127.0.0.1:{server.server_address[1]}")
        return server
    monkeypatch.setattr(setup, "ThreadingHTTPServer", server_factory)
    thread = threading.Thread(target=setup.main, daemon=True)
    thread.start()
    url = token = None
    fake_key = "sk-local-test-" + "x" * 32
    with httpx.Client(trust_env=False, timeout=2) as client:
        try:
            for _ in range(100):
                link = private / "setup-url"
                if link.exists() and link.read_text():
                    url = link.read_text()
                    break
                time.sleep(.01)
            assert url
            page = client.get(url)
            assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
            token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
            data = {"api_key": fake_key, "csrf_token": token}
            assert client.post(url, data=data, headers={"Origin": "https://foreign.example"}).status_code == 403
            assert client.post(url, data={"api_key": fake_key}).status_code == 403
            assert client.post(url, data=data, headers={"Host": "foreign.example"}).status_code == 403
            assert not key_file.exists()
            saved = client.post(url, data=data, headers={} if origin is None else {"Origin": origin})
            assert saved.status_code == 200
            assert fake_key not in saved.text
            assert key_file.read_text() == fake_key
            assert key_file.stat().st_mode & 0o777 == 0o600
            assert private.stat().st_mode & 0o777 == 0o700
        finally:
            if thread.is_alive() and url and token and not key_file.exists():
                client.post(url, data={"api_key": fake_key, "csrf_token": token})
            thread.join(3)
    assert not thread.is_alive()
