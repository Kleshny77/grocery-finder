"""Async RPC to one short-lived, windowless X5 API reader per search."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import signal
import time

import httpx

from .models import SourceResult
from .transport import NetworkBlocked, NeedsLogin
from .x5 import PyaterochkaScoped, x5_access_failure
from .worker_limit import add_worker_time, catalog_slot
from .background_worker import access_code, response_http_status


class BackgroundX5(PyaterochkaScoped):
    background_http = False

    def __init__(self, transport):
        super().__init__(transport)
        self.process = None
        self.rpc_lock = asyncio.Lock()
        self.failed_stores = {}
        if not hasattr(transport, "background_catalog_lock"):
            transport.background_catalog_lock = asyncio.Lock()

    async def search(self, request):
        async with catalog_slot(self.t.runtime, self.t.background_catalog_lock):
            return await self.search_with_worker(request)

    async def operation(self, request, callback):
        async with catalog_slot(self.t.runtime, self.t.background_catalog_lock):
            try:
                return await self.search_with_worker(request, callback)
            except httpx.HTTPStatusError as error:
                failure = x5_access_failure(error,'detail')
                if failure is None:
                    raise
                from .catalog_queue import CURSOR_FAILURE_COOLDOWN, CatalogQueue

                queue = CatalogQueue(self.t.runtime)
                retry_after = max(time.time()+CURSOR_FAILURE_COOLDOWN,failure.get('retry_after',0))
                queue.pause_source(self.id,retry_after)
                return SourceResult(source=self.id,status='network_blocked',read_method='access_check',
                    error_code=failure['code'],browser_evidence={'failure_scope':'source','read_failure':failure,
                                                                 'retry_after':queue.source_retry_after(self.id)},
                    message='Пятёрочка отложила чтение карточек филиалов.')

    async def search_with_worker(self, request, callback=None):
        from .catalog_queue import CURSOR_FAILURE_COOLDOWN, CatalogQueue, x5_access_retry_after

        self.failed_stores = {}
        runtime = getattr(self.t, "runtime", None)
        if runtime is not None:
            from .background_maintenance import read_status

            retry_after = read_status(runtime).get('source_paused_until',{}).get(self.id,0)
            if (runtime/'catalog-queue.sqlite3').is_file():
                retry_after = max(retry_after,CatalogQueue(runtime).source_retry_after(self.id))
            if retry_after > time.time():
                return SourceResult(source=self.id, status="network_blocked", error_code="backoff",
                    read_method="access_check", browser_evidence={"failure_scope":"source", "retry_after":retry_after},
                    message="Прямой каталог «Пятёрочки» на паузе после отказа доступа.")
        config_path = runtime / "background-x5.json" if runtime else None
        if not config_path or not config_path.is_file():
            if callback:return await callback(self)
            return await super().search(request)
        config = json.loads(config_path.read_text())
        if not config.get("enabled"):
            if callback:return await callback(self)
            return await super().search(request)
        python, browser = Path(config["python"]), Path(config["browser"])
        if not python.is_file() or not browser.is_file():
            return SourceResult(source=self.id, status="disabled",
                message="Фоновый движок X5 не установлен; видимые окна не запускаются.")
        # Engine serializes this provider; individual API calls also share one RPC lock.
        env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in ("API_KEY", "TOKEN", "PASSWORD"))}
        log_path = runtime / "background-x5.log"
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        try:
            with os.fdopen(fd, "ab") as log:
                started = time.monotonic()
                self.process = await asyncio.create_subprocess_exec(str(python),
                    str(Path(__file__).resolve().parents[1] / "background-x5-worker.py"), str(browser), str(runtime.resolve()),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                    env=env, start_new_session=True, limit=16 * 1024 * 1024)
                try:
                    ready = await self.receive(50)
                finally:
                    add_worker_time('worker_startup_seconds', started)
                if not ready.get("ready"):
                    reason = ready.get("error")
                    status = response_http_status(ready.get("http_status"))
                    redirected = ready.get("redirected_from_catalog") is True
                    fallback = reason if reason in ("captcha", "catalog_layout_unverified") else "access_check"
                    failure = {"stage":"startup", "code":access_code(status, fallback)}
                    if status is not None:
                        failure["http_status"] = status
                        retry = ready.get("retry_after")
                        headers = ({"Retry-After":retry} if isinstance(retry,str) and len(retry) <= 64
                                   and retry.isascii() and retry.isprintable() else {})
                        response = httpx.Response(status, headers=headers,
                                                  request=httpx.Request("GET", "https://5ka.ru/catalog/"))
                        error = httpx.HTTPStatusError("X5 catalog startup", request=response.request, response=response)
                        typed = x5_access_failure(error, "startup")
                        if typed is not None and (status in {401,403,429} or "retry_after" in typed):
                            failure = typed
                    evidence = {"failure_scope":"source", "read_failure":failure}
                    if status is not None:
                        evidence["http_status"] = status
                    if (status in {401,403,429} or "retry_after" in failure
                            or reason in ("access_blocked","captcha") or redirected):
                        queue = CatalogQueue(runtime)
                        pause = max(time.time() + CURSOR_FAILURE_COOLDOWN, failure.get("retry_after", 0))
                        queue.pause_source(self.id, pause)
                        evidence["retry_after"] = queue.source_retry_after(self.id)
                    message = "Пятёрочка: фоновая сессия не открыла каталог."
                    if redirected:
                        message += " Сайт перенаправил запрос за пределы страницы каталога."
                    elif status is not None:
                        message += f" HTTP {status}."
                    return SourceResult(source=self.id,
                        status="needs_login" if reason=="captcha" else "network_blocked",
                        error_code=failure["code"], browser_evidence=evidence,
                        read_method="access_check", message=message)
                if callback:return await callback(self)
                req = request.model_copy(update={"pyaterochka_store": None}) if request.pyaterochka_store == "nearby" else request
                result = await super().search(req)
                if result.read_method != 'access_check':
                    result.read_method = "native_browser"
                evidence = result.browser_evidence
                evidence["transport"] = "headless_camoufox_api"
                retry_until = x5_access_retry_after({'source':self.id,'read_failure':evidence.get('read_failure')},
                                                    result.error_code,time.time())
                if retry_until:
                    queue = CatalogQueue(runtime)
                    queue.pause_source(self.id,retry_until)
                    evidence['retry_after'] = queue.source_retry_after(self.id)
                if self.failed_stores and req.pyaterochka_store in self.failed_stores:
                    if evidence.get('failure_scope') != 'source':
                        evidence['failure_scope'] = 'branch'
                        result.error_code = self.failed_stores[req.pyaterochka_store]
                rejected_boundary = (bool(result.error_code)
                    and not evidence.get('pagination') and isinstance(evidence.get('read_failure'),dict)
                    and evidence['read_failure'].get('stage') in {'boundary','index'})
                unreadable_stores = set(evidence.get('unreadable_store_ids',()))
                result.browser_evidence["branches"] = [
                    {"store_id": store.id, "address": store.address, "distance_m": store.distance_m,
                     "state": "unavailable" if store.id in self.failed_stores or store.id in unreadable_stores
                              or rejected_boundary else
                              "offers" if any(o.store and o.store.id == store.id for o in result.offers) else "no_matches",
                     "matched": sum(bool(o.store and o.store.id == store.id) for o in result.offers),
                     "sales_channel": "direct"} for store in result.stores
                    if store.distance_m is not None and store.distance_m <= req.location.radius_m]
                result.message = ("Прямой розничный API X5 через отдельный процесс без окон. "
                                  "Обычная цена; физический остаток неизвестен, если сайт его не сообщил. " + result.message)
                return result
        except (NetworkBlocked, NeedsLogin) as error:
            return self.failure(error)
        finally:
            await self.close()

    async def receive(self, timeout=20):
        line = await asyncio.wait_for(self.process.stdout.readline(), timeout=timeout)
        if not line:
            raise NetworkBlocked("Фоновый X5 завершился до получения данных")
        return json.loads(line)

    async def get(self, url, **params):
        if self.process is None:
            return await super().get(url, **params)
        async with self.rpc_lock:
            from .budget import consume
            consume()
            self.process.stdin.write((json.dumps({"url": url, "params": params}) + "\n").encode())
            await self.process.stdin.drain()
            started = time.monotonic()
            try:raw = await self.receive()
            finally:add_worker_time('worker_read_seconds', started)
        match = re.search(r"/stores/([^/]+)/search$", url)
        if raw.get("error"):
            if match:
                self.failed_stores[match[1]] = 'catalog_read_failed'
            raise NetworkBlocked("Не удалось прочитать API X5")
        retry = raw.get("retry_after")
        retry_headers = {"Retry-After": retry} if isinstance(retry, str) and len(retry) <= 64 else {}
        if raw.get("status") != 200 or retry_headers or not isinstance(raw.get("data"), (dict, list)):
            if match:
                reason = "rate_limited" if retry_headers else "schema_changed" if raw.get("status") == 200 else "catalog_read_failed"
                self.failed_stores[match[1]] = access_code(raw.get("status"), reason)
            response = httpx.Response(raw.get("status", 502), request=httpx.Request("GET", url), headers=retry_headers)
            if retry_headers:
                raise httpx.HTTPStatusError("X5 requested a pause", request=response.request, response=response)
            response.raise_for_status()
            raise ValueError("Некорректный ответ API X5")
        data = raw["data"]
        if '/products/' in url and isinstance(data, dict):
            product = data.get('data')
            if not isinstance(product, dict):
                product = data
            product['_published_label_basis'] = raw.get('published_label_basis')
        return data

    async def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.returncode is None:
                process.stdin.write(b'{"close":true}\n')
                await process.stdin.drain()
                await asyncio.wait_for(process.wait(), timeout=6)
        except (BrokenPipeError, ConnectionResetError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        finally:
            if process.returncode is None:
                # This group belongs only to our isolated worker, never a user's browser.
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await process.wait()
