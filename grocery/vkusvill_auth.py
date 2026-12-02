"""Local-only preparation for VkusVill's registered personal OAuth client.

This helper neither registers an application nor proves a delivery address.
The user enters their emailed client credentials on the local setup page and
consents on VkusVill. No OpenAI/Pomerado key, history or ordering scope is used.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import stat
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from .budget import BudgetClient
from fastapi import Request

RESOURCE = "https://mcp.vkusvill.ru/mcp"
AUTHORIZE = "https://oauth.vkusvill.ru/oauth2/auth"
TOKEN = "https://oauth.vkusvill.ru/oauth2/token"
SCOPES = ("catalog.search", "offline_access")
RUNTIME = Path(__file__).resolve().parent.parent / ".runtime" / "vkusvill-oauth"

for logger_name in ("httpx", "httpcore"):
    logging.getLogger(logger_name).setLevel(logging.WARNING)


class VkusvillAuthError(ValueError):
    pass


def _redirect(value):
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError as error:
        raise VkusvillAuthError("Нужен корректный локальный порт Redirect URI.") from error
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.username or parsed.password or parsed.query or parsed.fragment or not port or not parsed.path:
        raise VkusvillAuthError("Нужен зарегистрированный локальный Redirect URI с портом и путём callback.")
    return value


class VkusvillAuth:
    def __init__(self, runtime: Path = RUNTIME, *, transport=None, clock=time.time):
        self.runtime = Path(runtime)
        self.transport = transport
        self.clock = clock
        self.refresh_lock = asyncio.Lock()

    def _write(self, name, value):
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.runtime, 0o700)
        target = self.runtime / name
        temporary = self.runtime / ("." + name + "." + secrets.token_hex(8))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(value, stream)
            os.replace(temporary, target)
            os.chmod(target, 0o600)
        finally:
            temporary.unlink(missing_ok=True)

    def _read(self, name):
        path = self.runtime / name
        if not path.is_file():
            raise VkusvillAuthError("Локальные данные входа ещё не настроены.")
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise VkusvillAuthError("Файл входа должен быть доступен только владельцу компьютера.")
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, OSError) as error:
            raise VkusvillAuthError("Не удалось прочитать локальные данные входа.") from error

    def save_client(self, client_id: str, client_secret: str, redirect_uri: str):
        if not client_id.strip() or not client_secret.strip() or max(len(client_id), len(client_secret)) > 4096:
            raise VkusvillAuthError("Введите ID и секрет клиента из письма ВкусВилла в локальную форму.")
        redirect_uri = _redirect(redirect_uri.strip())
        self._write("client.json", {"client_id": client_id.strip(), "client_secret": client_secret.strip(), "redirect_uri": redirect_uri})
        # A new client must not inherit another client's account authorization.
        for name in ("tokens.json", "pending.json"):
            (self.runtime / name).unlink(missing_ok=True)

    def status(self):
        token = {}
        if (self.runtime / "tokens.json").exists():
            token = self._read("tokens.json")
        return {"client_configured": (self.runtime / "client.json").is_file(),
                "authorized": bool(token.get("access_token") and token.get("expires_at", 0) > self.clock()),
                "refresh_available": bool(token.get("refresh_token")), "expires_at": token.get("expires_at"),
                "address_verified": False,
                "note": "OAuth относится к каталогу адреса в личном кабинете. Сам по себе вход не подтверждает выбранный дом и остаток физического магазина."}

    def start_pkce(self):
        client = self._read("client.json")
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        fingerprint = hashlib.sha256((client["client_id"] + client["redirect_uri"]).encode()).hexdigest()
        self._write("pending.json", {"state": state, "verifier": verifier, "created_at": self.clock(), "client": fingerprint})
        return AUTHORIZE + "?" + urlencode({"response_type": "code", "response_mode": "query",
            "client_id": client["client_id"], "redirect_uri": client["redirect_uri"], "scope": " ".join(SCOPES),
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE})

    async def _token_request(self, data, previous=None):
        try:
            async with BudgetClient(transport=self.transport, timeout=20, follow_redirects=False) as client:
                response = await client.post(TOKEN, data=data, headers={"Accept": "application/json"})
                if response.status_code != 200:
                    raise VkusvillAuthError("ВкусВилл отклонил обмен токена. Проверьте регистрацию клиента или выполните вход заново.")
                payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            if isinstance(error, VkusvillAuthError):
                raise
            raise VkusvillAuthError("Не удалось безопасно завершить обмен токена ВкусВилла.") from error
        previous = previous or {}
        try:
            expiry = float(payload["expires_in"])
            access = payload["access_token"]
            scopes = set(payload.get("scope", previous.get("scope", " ".join(SCOPES))).split())
            if isinstance(payload["expires_in"], bool) or not isinstance(access, str) or not access or not math.isfinite(expiry) or expiry <= 0 or str(payload.get("token_type", "")).lower() != "bearer" or "catalog.search" not in scopes or not scopes.issubset(SCOPES):
                raise ValueError
            refresh = payload.get("refresh_token") or previous.get("refresh_token")
            if refresh is not None and not isinstance(refresh, str):
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            raise VkusvillAuthError("Ответ входа не содержит пригодного токена для чтения каталога.") from error
        self._write("tokens.json", {"access_token": access, "refresh_token": refresh,
                    "expires_at": self.clock() + expiry, "scope": " ".join(sorted(scopes))})

    async def finish_callback(self, callback_url: str):
        client, pending = self._read("client.json"), self._read("pending.json")
        received, expected = urlparse(callback_url), urlparse(client["redirect_uri"])
        params = parse_qs(received.query, keep_blank_values=True)
        age = self.clock() - pending.get("created_at", 0)
        fingerprint = hashlib.sha256((client["client_id"] + client["redirect_uri"]).encode()).hexdigest()
        state = params.get("state", [])
        if (received.scheme, received.netloc, received.path) != (expected.scheme, expected.netloc, expected.path) or received.fragment or len(state) != 1 or not hmac.compare_digest(state[0].encode(), pending.get("state", "").encode()) or age < 0 or age > 600 or fingerprint != pending.get("client"):
            raise VkusvillAuthError("Callback не соответствует начатому входу или устарел. Начните вход заново.")
        code = params.get("code", [])
        if params.get("error"):
            (self.runtime / "pending.json").unlink(missing_ok=True)
            raise VkusvillAuthError("Доступ не был подтверждён на сайте ВкусВилла.")
        if len(code) != 1 or not code[0] or len(code[0]) > 4096:
            raise VkusvillAuthError("В callback отсутствует единственный временный код.")
        try:
            # Consume once before awaiting the network; duplicate callbacks cannot
            # exchange the same code or reset a successfully saved token.
            (self.runtime / "pending.json").unlink()
        except FileNotFoundError as error:
            raise VkusvillAuthError("Этот callback уже был обработан.") from error
        await self._token_request({"grant_type": "authorization_code", "client_id": client["client_id"],
            "client_secret": client["client_secret"], "code": code[0], "redirect_uri": client["redirect_uri"],
            "code_verifier": pending["verifier"], "resource": RESOURCE})
        return self.status()

    async def access_token(self):
        """Internal provider use only: never return this value through an MCP tool."""
        async with self.refresh_lock:
            token = self._read("tokens.json")
            if token.get("expires_at", 0) > self.clock() + 60:
                return token["access_token"]
            client = self._read("client.json")
            if not token.get("refresh_token"):
                raise VkusvillAuthError("Сессия истекает; нужен новый вход на сайте ВкусВилла.")
            await self._token_request({"grant_type": "refresh_token", "client_id": client["client_id"],
                "client_secret": client["client_secret"], "refresh_token": token["refresh_token"], "resource": RESOURCE}, previous=token)
            return self._read("tokens.json")["access_token"]


def create_app(auth: VkusvillAuth | None = None):
    """Standalone local form/callback. Including it does not start any OAuth flow."""
    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    auth = auth or VkusvillAuth()
    app = FastAPI(title="Вход во ВкусВилл", docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def local_origin(request: Request, call_next):
        if request.headers.get("origin") and request.headers["origin"] != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "Запрос с другого сайта отклонён."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
        return response

    @app.get("/vkusvill/auth", response_class=HTMLResponse)
    async def setup(request: Request):
        callback = str(request.base_url).rstrip("/") + "/vkusvill/auth/callback"
        return f'''<!doctype html><html lang="ru"><meta charset="utf-8"><title>Вход во ВкусВилл</title>
<style>body{{font:17px system-ui;max-width:700px;margin:50px auto;padding:20px}}input,button{{display:block;font:inherit;margin:12px 0;padding:10px;width:100%;box-sizing:border-box}}a{{color:#246d4a}}</style>
<h1>Личный каталог ВкусВилла</h1><p>Сначала самостоятельно зарегистрируйте приложение на <a href="https://vkusvill.ru/oauth/registration/" rel="noreferrer">сайте ВкусВилла</a>. Redirect URI: <code>{callback}</code>.</p>
<p>ID и секрет из письма вводятся только здесь и сохраняются на этом компьютере. В чат их отправлять не нужно.</p>
<form method="post" action="/vkusvill/auth/client"><label>ID клиента<input name="client_id" type="password" required autocomplete="off"></label><label>Секрет клиента<input name="client_secret" type="password" required autocomplete="off"></label><label>Зарегистрированный Redirect URI<input name="redirect_uri" value="{callback}" required></label><button>Сохранить данные клиента</button></form>
<p><a href="/vkusvill/auth/start">Продолжить вход на сайте ВкусВилла</a></p><p>Этот вход сам по себе не подтверждает адрес доставки и остатки физического магазина.</p></html>'''

    @app.post("/vkusvill/auth/client")
    async def save_client(request: Request):
        raw = await request.body()
        if len(raw) > 16384 or not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            return JSONResponse({"detail": "Используйте локальную форму настройки."}, status_code=400)
        try:
            fields = parse_qs(raw.decode(), keep_blank_values=True)
            if set(fields) != {"client_id", "client_secret", "redirect_uri"} or any(len(value) != 1 for value in fields.values()):
                raise VkusvillAuthError("Не удалось прочитать поля настройки.")
            auth.save_client(*(fields[key][0] for key in ("client_id", "client_secret", "redirect_uri")))
        except (ValueError, UnicodeError):
            return JSONResponse({"detail": "Проверьте поля клиента и локальный Redirect URI."}, status_code=400)
        return RedirectResponse("/vkusvill/auth", status_code=303)

    @app.get("/vkusvill/auth/start")
    async def start():
        try:
            return RedirectResponse(auth.start_pkce(), status_code=303)
        except VkusvillAuthError as error:
            return JSONResponse({"detail": str(error)}, status_code=400)

    @app.get("/vkusvill/auth/callback", response_class=HTMLResponse)
    async def callback(request: Request):
        try:
            await auth.finish_callback(str(request.url))
        except VkusvillAuthError:
            return HTMLResponse("Вход не завершён. Вернитесь к локальной настройке и повторите вход; код и секреты не выводятся.", status_code=400)
        return HTMLResponse("Вход во ВкусВилл подтверждён. Эта вкладка больше не нужна. Адрес доставки проверяется отдельно.")

    @app.get("/vkusvill/auth/status")
    async def status():
        try:
            return auth.status()
        except VkusvillAuthError as error:
            return JSONResponse({"detail": str(error)}, status_code=400)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8851)
    args = parser.parse_args()
    import uvicorn
    # Query strings on the callback contain temporary credentials.
    uvicorn.run(create_app(), host="127.0.0.1", port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
