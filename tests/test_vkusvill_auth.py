import base64
import hashlib
import json
import os
import stat
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from grocery.vkusvill_auth import RESOURCE, SCOPES, TOKEN, VkusvillAuth, VkusvillAuthError, create_app


REDIRECT = "http://127.0.0.1:8851/vkusvill/auth/callback"


def auth(tmp_path, handler=None, clock=None):
    instance = VkusvillAuth(tmp_path / "private", transport=httpx.MockTransport(handler) if handler else None,
                            clock=clock or (lambda: 1000.0))
    instance.save_client("client-id-example", "client-secret-example", REDIRECT)
    return instance


def callback(start, *, state=None):
    query = parse_qs(urlparse(start).query)
    return REDIRECT + "?" + urlencode({"code": "temporary-code", "state": state or query["state"][0]})


def token_response(access="access-example", **changes):
    return {"access_token": access, "refresh_token": "refresh-example", "expires_in": 3600,
            "token_type": "Bearer", "scope": " ".join(SCOPES), **changes}


def test_local_credentials_stay_private_and_status_never_exposes_values(tmp_path):
    instance = auth(tmp_path)
    instance.start_pkce()
    assert stat.S_IMODE(instance.runtime.stat().st_mode) == 0o700
    for name in ("client.json", "pending.json"):
        assert stat.S_IMODE((instance.runtime / name).stat().st_mode) == 0o600
    assert instance.status()["client_configured"]
    assert not instance.status()["address_verified"]
    assert "client-secret-example" not in str(instance.status())
    assert "client-id-example" not in str(instance.status())
    os.chmod(instance.runtime / "client.json", 0o644)
    with pytest.raises(VkusvillAuthError, match="только владельцу"):
        instance.start_pkce()


def test_pkce_uses_s256_and_only_catalog_with_refresh_scope(tmp_path):
    instance = auth(tmp_path)
    query = parse_qs(urlparse(instance.start_pkce()).query)
    pending = json.loads((instance.runtime / "pending.json").read_text())
    expected = base64.urlsafe_b64encode(hashlib.sha256(pending["verifier"].encode()).digest()).decode().rstrip("=")
    assert query["code_challenge"] == [expected]
    assert query["code_challenge_method"] == ["S256"]
    assert set(query["scope"][0].split()) == {"catalog.search", "offline_access"}
    assert query["resource"] == [RESOURCE]
    assert query["redirect_uri"] == [REDIRECT]
    assert "client_secret" not in query


@pytest.mark.parametrize("redirect", ["https://evil.example/callback", "http://127.0.0.1/callback",
                                      "http://user:password@localhost:8851/callback", "http://127.0.0.1:8851/callback?code=x"])
def test_client_setup_rejects_nonlocal_or_ambiguous_redirects(tmp_path, redirect):
    with pytest.raises(VkusvillAuthError):
        VkusvillAuth(tmp_path).save_client("id", "secret", redirect)


@pytest.mark.asyncio
async def test_callback_checks_state_and_exact_uri_before_token_exchange(tmp_path):
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=token_response())
    instance = auth(tmp_path, handler)
    start = instance.start_pkce()
    for bad in [callback(start, state="wrong"), callback(start, state="неверное"), callback(start).replace(":8851/", ":8852/"), callback(start) + "&state=duplicate"]:
        with pytest.raises(VkusvillAuthError):
            await instance.finish_callback(bad)
    assert requests == []
    status = await instance.finish_callback(callback(start))
    assert status["authorized"] and not status["address_verified"]
    assert len(requests) == 1 and str(requests[0].url) == TOKEN
    body = parse_qs(requests[0].content.decode())
    assert body["client_secret"] == ["client-secret-example"]
    assert body["code_verifier"]
    assert requests[0].headers.get("authorization") is None  # client_secret_post
    with pytest.raises(VkusvillAuthError):
        await instance.finish_callback(callback(start))
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_stale_callback_and_denial_do_not_exchange_code(tmp_path):
    clock = [1000.0]
    instance = auth(tmp_path, clock=lambda: clock[0])
    start = instance.start_pkce()
    clock[0] += 601
    with pytest.raises(VkusvillAuthError, match="устарел"):
        await instance.finish_callback(callback(start))
    start = instance.start_pkce()
    state = parse_qs(urlparse(start).query)["state"][0]
    with pytest.raises(VkusvillAuthError, match="не был подтверждён"):
        await instance.finish_callback(REDIRECT + "?" + urlencode({"state": state, "error": "access_denied"}))
    assert not (instance.runtime / "pending.json").exists()


@pytest.mark.asyncio
async def test_refresh_rotates_access_and_preserves_omitted_refresh_token(tmp_path):
    calls = []
    def handler(request):
        body = parse_qs(request.content.decode())
        calls.append(body)
        if body["grant_type"] == ["authorization_code"]:
            return httpx.Response(200, json=token_response(expires_in=120))
        data = token_response("new-access-example")
        data.pop("refresh_token")
        return httpx.Response(200, json=data)
    clock = [1000.0]
    instance = auth(tmp_path, handler, lambda: clock[0])
    await instance.finish_callback(callback(instance.start_pkce()))
    assert await instance.access_token() == "access-example"
    assert len(calls) == 1
    clock[0] += 61
    assert await instance.access_token() == "new-access-example"
    assert calls[1]["refresh_token"] == ["refresh-example"]
    assert instance.status()["refresh_available"]
    assert "new-access-example" not in str(instance.status())


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [httpx.Response(400, json={"error_description": "private-token-example"}),
                                      httpx.Response(302, headers={"Location": "https://evil.example/token"}),
                                      httpx.Response(200, json=token_response(scope="catalog.search purchase_history.read")),
                                      httpx.Response(200, text=json.dumps(token_response(expires_in=float("inf"))))])
async def test_exchange_errors_never_echo_secret_or_follow_redirect(response, tmp_path):
    requests = []
    def handler(request):
        requests.append(request)
        return response
    instance = auth(tmp_path, handler)
    with pytest.raises(VkusvillAuthError) as error:
        await instance.finish_callback(callback(instance.start_pkce()))
    assert "private-token-example" not in str(error.value)
    assert "client-secret-example" not in str(error.value)
    assert len(requests) == 1


def test_local_setup_form_does_not_render_credentials_or_allow_foreign_origin(tmp_path):
    instance = auth(tmp_path)
    with TestClient(create_app(instance), base_url="http://127.0.0.1:8851") as client:
        page = client.get("/vkusvill/auth")
        assert page.status_code == 200 and REDIRECT in page.text
        assert "client-secret-example" not in page.text
        assert client.get("/vkusvill/auth/status").json()["address_verified"] is False
        rejected = client.post("/vkusvill/auth/client", data={"client_id": "id", "client_secret": "secret", "redirect_uri": REDIRECT}, headers={"Origin": "https://evil.example"})
        assert rejected.status_code == 403
