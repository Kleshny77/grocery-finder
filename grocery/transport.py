from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
from .budget import BudgetClient
from .magnit_photo_cache import MagnitPhotoCache


class NeedsLogin(RuntimeError):
    pass


class NetworkBlocked(RuntimeError):
    pass


SITES = {"pyaterochka": "https://5ka.ru/", "magnit": "https://magnit.ru/",
         "perekrestok": "https://www.perekrestok.ru/", "lavka": "https://lavka.yandex.ru/",
         "ozon_fresh": "https://www.ozon.ru/category/supermarket-25000/?miniapp=supermarket",
         "globus": "https://www.globus.ru/", "winelab": "https://www.winelab.ru/",
         "chizhik": "https://chizhik.club/", "fixprice": "https://fix-price.com/"}
SITES.update({"samokat": "https://samokat.ru/", "kuper": "https://kuper.ru/",
              "spar": "https://myspar.ru/", "auchan": "https://www.auchan.ru/",
              "metro": "https://online.metro-cc.ru/", "okey": "https://www.okeydostavka.ru/",
              "yarche": "https://yarcheplus.ru/", "monetka": "https://monetka.ru/",
              "vkusvill": "https://vkusvill.ru/", "lenta": "https://lenta.com/"})
SITES["dixy"] = "https://dixy.ru/"
SITES.update({'krasnoe_beloe': 'https://krasnoeibeloe.ru/', 'yarche': 'https://xn--80akiai2b0bl4e.xn--p1ai/', 'bristol': 'https://bristol.ru/', 'azbuka': 'https://av.ru/', 'milti': 'https://www.mealty.ru/', 'ermolino': 'https://www.ermolino-produkty.ru/', 'buhanka': 'https://buhanka.ru/', 'amwine': 'https://amwine.ru/', 'yarche_online': 'https://yarcheplus.ru/'})

class Transport:
    def __init__(self, runtime: Path):
        self.runtime = runtime
        self.http = BudgetClient(timeout=httpx.Timeout(18, connect=8), follow_redirects=True,
                                      headers={"User-Agent": "Mozilla/5.0 PersonalGroceryFinder/0.1", "Accept-Language": "ru-RU,ru;q=0.9",
                                               "Cache-Control": "no-cache", "Pragma": "no-cache"})
        self.cache: dict[str, tuple[float, object]] = {}
        self.magnit_photo_cache = MagnitPhotoCache()
        self.contexts = {}
        self.pages = {}
        self.locks = {}
        self.playwright = None
        self.browser_start_lock = asyncio.Lock()
        self.browser_launch_lock = asyncio.Lock()
        self.x5_http = None
        self.x5_http_lock = asyncio.Lock()
        # HTTP is the default. A browser worker is opt-in and always headless.
        self.browser_enabled = os.environ.get("GROCERY_BROWSER", "0") == "1"

    async def release_browsers(self):
        sources = sorted(self.contexts)
        for source in sources:
            await self.release_source_browser(source)
        if self.playwright:
            await self.playwright.stop()
            self.playwright = None
        return {"status": "closed", "closed_sources": sources, "private_sessions_preserved": True,
                "message": "Фоновые процессы остановлены, сохранённые входы остались. Поиск не открывает видимые окна."}

    async def release_source_browser(self, source):
        """Close one owned window after reading, retaining the login profile."""
        context = self.contexts.pop(source, None)
        self.pages.pop(source, None)
        if context:
            try:
                await context.close()
            except Exception:
                pass

    async def close(self):
        await self.release_browsers()
        if self.x5_http is not None:
            await self.x5_http.close()
        await self.http.aclose()

    async def x5_json(self, url, *, params):
        """Read the native catalog without starting a browser or an AI model."""
        if not url.startswith("https://5d.5ka.ru/api/"):
            raise ValueError("Unexpected X5 catalog origin")
        from .budget import consume
        consume()
        async with self.x5_http_lock:
            if self.x5_http is None:
                from curl_cffi.requests import AsyncSession
                identity = self.runtime / "x5-anonymous-device"
                try:
                    device = str(uuid.UUID(identity.read_text().strip()))
                except (OSError, ValueError):
                    device = str(uuid.uuid4())
                    identity.write_text(device)
                    identity.chmod(0o600)
                self.x5_http = AsyncSession(impersonate="chrome", max_clients=1, timeout=10,
                    headers={"Accept": "application/json, text/plain, */*",
                             "Accept-Language": "ru-RU,ru;q=0.9", "Origin": "https://5ka.ru",
                             "Referer": "https://5ka.ru/catalog/", "X-APP-VERSION": "0.1.1.dev",
                             "X-PLATFORM": "webapp", "X-DEVICE-ID": device,
                             "X-Tenant-Id": "TC5",
                             "X-Capabilities": "tenant=ts5;clientVersion=0.1.1;timezone=+3;OS=webapp/;teamId=5m",
                             "X-CAN-RECEIVE-PUSH": "true", "format": "json",
                             "Cache-Control": "no-cache"})
            response = await self.x5_http.get(url, params=params, max_redirects=2)
            if response.status_code == 403:
                raise NetworkBlocked("X5 rejected the catalog request")
            if response.status_code >= 400:
                # Never attach the upstream block page, IP or session to errors.
                safe = httpx.Response(response.status_code, request=httpx.Request("GET", url))
                safe.raise_for_status()
            return response.json()

    async def kuper_stores(self, latitude, longitude):
        from .budget import consume
        consume()
        from curl_cffi.requests import AsyncSession
        url = "https://kuper.ru/api/v2/stores"
        params = {"lat": latitude, "lon": longitude, "shipping_method": "delivery"}
        async with AsyncSession(impersonate="chrome", max_clients=1, timeout=10) as client:
            response = await client.get(url, params=params, max_redirects=2)
            return httpx.Response(response.status_code, content=response.content,
                                  headers={"Content-Type": response.headers.get("content-type", "")},
                                  request=httpx.Request("GET", url, params=params))

    async def cached_json(self, url, *, ttl=3600, **kwargs):
        key = url + json.dumps(kwargs, sort_keys=True, ensure_ascii=False)
        import time
        hit = self.cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        data = await self.json(url, **kwargs)
        self.cache[key] = (time.monotonic(), data)
        return data

    async def json(self, url: str, *, source: str | None = None, method="GET", browser_fallback=False, **kwargs):
        try:
            response = await self.http.request(method, url, **kwargs)
            if response.status_code == 403 and ("Проблемы со связью" in response.text or "Service_connect@x5" in response.text):
                raise NetworkBlocked("Сайт X5 блокирует это соединение до авторизации. Вход в аккаунт не запрашивается; источник временно недоступен.")
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPStatusError, ValueError) as e:
            if source and browser_fallback and self.browser_enabled:
                return await self.browser_json(source, url, method=method, **kwargs)
            raise e

    async def page(self, source: str, visible=False):
        if visible:
            raise NeedsLogin("Интерактивные окна отключены. Нужна серверная авторизация фонового подключения.")
        if not self.browser_enabled:
            raise NetworkBlocked("Фоновое подключение этого магазина ещё не настроено. Окна браузера не открываются.")
        if source not in SITES:
            raise ValueError("Неизвестный магазин")
        if source in self.pages:
            return self.pages[source]
        from playwright.async_api import async_playwright
        async with self.browser_start_lock:
            if self.playwright is None:
                self.playwright = await async_playwright().start()
        directory = self.runtime / "profiles" / source
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        chrome = Path("/Applications/Google Chrome.app").exists()
        # Starting several full Chrome profiles at once overwhelms small Macs.
        # Their catalog requests may run concurrently once each browser is ready.
        async with self.browser_launch_lock:
            context = await self.playwright.chromium.launch_persistent_context(
                str(directory), channel="chrome" if chrome else None,
                headless=True,
                chromium_sandbox=True,
                locale="ru-RU", viewport={"width": 1280, "height": 900})
        self.contexts[source] = context
        page = context.pages[0] if context.pages else await context.new_page()
        self.pages[source] = page
        try:
            await page.goto(SITES[source], wait_until="domcontentloaded", timeout=30000)
        except Exception:
            # Keep a visible login window usable even when the site has slow subresources.
            if not visible:
                raise NeedsLogin(f"{source}: фоновый доступ не подтверждён")
        return page

    async def login(self, source: str):
        if source not in SITES:
            raise ValueError("Неизвестный магазин")
        return {"source": source, "opened": False, "status": "interactive_disabled",
                "message": "Окна и управление компьютером отключены. Магазину нужно фоновое подключение через API/MCP."}

    async def browser_json(self, source, url, method="GET", params=None, json=None, headers=None, **_):
        lock = self.locks.setdefault(source, asyncio.Lock())
        async with lock:
            page = await self.page(source)
            if params:
                import urllib.parse
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
            try:
                result = await page.evaluate("""async ({url, method, body, headers}) => {
                const r = await fetch(url, {method, credentials:'include', cache:'no-store', headers: {
                    'Accept':'application/json', ...(body ? {'Content-Type':'application/json'} : {}), ...headers
                }, ...(body ? {body:JSON.stringify(body)} : {})});
                const text = await r.text(); let data; try {data=JSON.parse(text)} catch {data=null}
                return {status:r.status, data};
                }""", {"url": url, "method": method, "body": json, "headers": headers or {}})
            except Exception as e:
                raise NeedsLogin(f"{source}: требуется авторизация фонового подключения") from e
            if result["status"] in (401, 403, 429):
                raise NeedsLogin(f"{source}: сайт отклонил фоновый доступ")
            if result["status"] >= 400:
                request = httpx.Request(method, url)
                response = httpx.Response(result["status"], request=request)
                response.raise_for_status()
            if result["data"] is None:
                raise RuntimeError(f"{source}: сайт вернул страницу вместо данных каталога")
            return result["data"]
