"""One isolated, windowless browser worker; shared lifecycle for catalog adapters."""
import asyncio
import json
import os
from pathlib import Path
import signal
import time
from .models import SourceResult
from .transport import NetworkBlocked
from .worker_limit import add_worker_time, catalog_slot


class CatalogHTTPError(NetworkBlocked):
    def __init__(self, status, message='Магазин отклонил чтение каталога в фоне.'):
        super().__init__(message)
        self.http_status = response_http_status(status)


class CatalogAccessBlocked(CatalogHTTPError):
    """The retailer explicitly rejected an HTTP read."""

    def __init__(self, status):
        super().__init__(status, 'Магазин ограничил доступ к каталогу.')
        self.code = access_code(status)


class CatalogFormatError(NetworkBlocked):
    """The response did not contain the expected JSON data."""


def access_code(status, default='access_check'):
    return {401: 'needs_login', 403: 'http_forbidden', 429: 'rate_limited'}.get(status, default)


def response_http_status(status):
    return status if type(status) is int and 100 <= status <= 599 else None


class BackgroundCatalogWorker:
    background_http = False

    def __init__(self, transport):
        self.t, self.process = transport, None
        if not hasattr(transport, 'background_catalog_lock'):
            transport.background_catalog_lock = asyncio.Lock()

    async def receive(self, timeout=20):
        line = await asyncio.wait_for(self.process.stdout.readline(), timeout)
        if not line:
            raise NetworkBlocked('Фоновый процесс завершился до ответа каталога.')
        return json.loads(line)

    async def read(self, command, timeout=20):
        from .budget import consume
        consume()
        self.process.stdin.write((json.dumps(command) + '\n').encode())
        await self.process.stdin.drain()
        started = time.monotonic()
        try:
            raw = await self.receive(timeout)
        finally:
            add_worker_time('worker_read_seconds', started)
        status = raw.get('status')
        if status in {401, 403, 429}:
            raise CatalogAccessBlocked(status)
        if status != 200:
            raise CatalogHTTPError(status)
        if not isinstance(raw.get('data'), dict):
            raise CatalogFormatError('Ответ HTTP 200 не содержит данных каталога.')
        return raw['data']

    async def search(self, req):
        return await self.with_worker(lambda: self.read_catalog(req))

    async def with_worker(self, operation, *, ready_timeout=55):
        async with catalog_slot(self.t.runtime, self.t.background_catalog_lock):
            return await self._run_worker(operation, ready_timeout)

    def startup_failure_evidence(self, evidence, code, status=None):
        return evidence

    async def _run_worker(self, operation, ready_timeout):
        runtime = self.t.runtime
        path = runtime / f'background-{self.worker_name}.json'
        config = json.loads(path.read_text()) if path.is_file() else {}
        cooldown_path = runtime / f'background-{self.worker_name}-cooldown.json'
        try:
            cooldown = json.loads(cooldown_path.read_text())
        except (OSError, ValueError):
            cooldown = {}
        if cooldown.get('until', 0) > time.time():
            return SourceResult(source=self.id, status='network_blocked', read_method='access_check',
                error_code='cooldown',
                message=f'{self.name}: предыдущая попытка не открыла адресный каталог. Повторные запуски временно ограничены, чтобы не нагружать Mac и сайт.')
        python, browser = Path(config.get('python', '')), Path(config.get('browser', ''))
        if not config.get('enabled') or not python.is_file() or not browser.is_file():
            return SourceResult(source=self.id, status='disabled', read_method='access_check',
                                message=f'Фоновый каталог {self.name} не настроен.')
        env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in ('API_KEY', 'TOKEN', 'PASSWORD'))}
        fd = os.open(runtime / f'background-{self.worker_name}.log', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        ready = None
        try:
            with os.fdopen(fd, 'ab') as log:
                starting = time.monotonic()
                self.process = await asyncio.create_subprocess_exec(str(python),
                    str(Path(__file__).resolve().parents[1] / f'background-{self.worker_name}-worker.py'), str(browser),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                    env=env, start_new_session=True, limit=16 * 1024 * 1024)
                try:ready = await self.receive(ready_timeout)
                finally:add_worker_time('worker_startup_seconds', starting)
                if not ready.get('ready'):
                    seconds = min(max(config.get('failure_cooldown_seconds', 0), 0), 3600)
                    if seconds:
                        cooldown_path.write_text(json.dumps({'until': time.time() + seconds}))
                        cooldown_path.chmod(0o600)
                    issue=ready.get('error')
                    reason=issue if issue in {'captcha', 'catalog_layout_unverified', 'needs_setup'} else 'access_check'
                    status=ready.get('http_status')
                    code=access_code(status, reason)
                    message=f'{self.name}: фоновая сессия не открыла каталог.'
                    if type(status) is int and 100 <= status <= 599:
                        message+=f' HTTP {status}.'
                    return SourceResult(source=self.id,
                        status='network_blocked', read_method='access_check',
                        error_code=code,
                        browser_evidence=self.startup_failure_evidence(
                            {'failure_scope':'source', 'http_status':status}, code, status),
                        message=message)
                cooldown_path.unlink(missing_ok=True)
                return await operation()
        except (NetworkBlocked, asyncio.TimeoutError, BrokenPipeError, ConnectionResetError) as error:
            code = (error.code if isinstance(error, CatalogAccessBlocked) else
                    'schema_changed' if isinstance(error, CatalogFormatError) else
                    'timeout' if isinstance(error, asyncio.TimeoutError) else 'catalog_read_failed')
            evidence = {'failure_scope':'branch' if ready and ready.get('ready') and self.worker_name=='dixy' else 'source'}
            if not ready or not ready.get('ready'):
                evidence = self.startup_failure_evidence(evidence, code, getattr(error, 'http_status', None))
            return SourceResult(source=self.id, status='network_blocked', read_method='access_check',
                error_code=code, browser_evidence=evidence,
                message=f'Не удалось прочитать каталог {self.name} в фоне.')
        finally:
            await self.close()

    async def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.returncode is None:
                process.stdin.write(b'{"close":true}\n')
                await process.stdin.drain()
                await asyncio.wait_for(process.wait(), 6)
        except (BrokenPipeError, ConnectionResetError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await process.wait()
