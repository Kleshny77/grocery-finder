"""Small stdio MCP front door; one shared local HTTP service owns all sessions."""
from __future__ import annotations

import os
import fcntl
import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from .models import DixyStoreId, PyaterochkaStore, SearchLimit
from .zones import location_for

for logger_name in ("httpx", "httpcore"):
    logging.getLogger(logger_name).setLevel(logging.WARNING)

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8847"
STARTUP_SECONDS = 35
STARTUP_LOCK_SECONDS = STARTUP_SECONDS + 5
mcp = FastMCP("grocery-finder", instructions="Background API/MCP execution only. Never use computer use, visible windows, native apps, desktop attachment or focus changes. Reviewed isolated headless workers run automatically where configured. Missing or blocked connectors stay unavailable. Never automatically create connectors or call paid models. Сравнивай только найденные предложения. Сначала наличие в радиусе 3 км от выбранного адреса, затем доставка. Всегда сообщай, какие магазины не ответили, какие данные неизвестны и входит ли доставка в цену. Оценка КБЖУ: меньше калорий, больше белка и клетчатки. Не называй непроверенные остатки подтверждёнными.")


class CatalogStartupError(RuntimeError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _catalog_ready(client):
    try:
        response = client.get('/health')
    except httpx.ConnectError:
        return False
    except httpx.TransportError:
        raise CatalogStartupError('catalog_health_unreachable',
                                  'Локальный каталог не ответил на проверку готовности.') from None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or payload.get('service') != 'grocery-finder':
        raise CatalogStartupError('unexpected_local_service', 'На 127.0.0.1:8847 отвечает другой сервис.')
    if response.status_code != 200 or payload.get('ok') is not True:
        raise CatalogStartupError('catalog_not_ready', 'Локальный каталог запущен, но не готов к проверке.')
    return True


def ensure_server():
    with httpx.Client(base_url=BASE, timeout=.75, trust_env=False) as client:
        try:
            if _catalog_ready(client):
                return
        except CatalogStartupError as error:
            if error.code == 'unexpected_local_service':
                raise
        runtime = ROOT / '.runtime'
        runtime.mkdir(exist_ok=True, mode=0o700)
        os.chmod(runtime, 0o700)
        deadline = time.monotonic() + STARTUP_LOCK_SECONDS
        lock_fd = os.open(runtime / 'server-start.lock', os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(lock_fd, 'a') as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise CatalogStartupError('startup_lock_timeout', 'Другой клиент ещё запускает локальный каталог.')
                    time.sleep(.15)
            try:
                if _catalog_ready(client):
                    return
            except CatalogStartupError as error:
                if error.code == 'unexpected_local_service':
                    raise
                _wait_for_catalog(client)
                return
            fd = os.open(runtime / 'server.log', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, 'a') as log:
                os.fchmod(log.fileno(), 0o600)
                process = subprocess.Popen([sys.executable, '-m', 'grocery.server'], cwd=ROOT, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=log, start_new_session=True)
            _wait_for_catalog(client, process)


def _wait_for_catalog(client, process=None):
    deadline = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < deadline:
        try:
            if _catalog_ready(client):
                return
        except CatalogStartupError as error:
            if error.code == 'unexpected_local_service':
                raise
        if process is not None and process.poll() is not None:
            raise CatalogStartupError('catalog_process_exited', 'Локальный каталог завершился при запуске. Подробности в .runtime/server.log.')
        time.sleep(.15)
    if process is not None and process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    raise CatalogStartupError('catalog_startup_timeout', 'Локальный каталог не ответил при запуске. Подробности в .runtime/server.log.')


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def search_groceries(query: str, mode: Literal["price", "nutrition", "balanced"] = "balanced",
                           radius_m: int | None = None, limit: SearchLimit = 12, sources: list[str] | None = None,
                           min_protein: float | None = None, min_fiber: float | None = None,
                           max_kcal: float | None = None, max_price_per_kg: float | None = None,
                           exclude: list[str] | None = None, allow_loyalty: bool = False,
                           quantity: int = 1, refresh: bool = True, verified_only: bool = True, catalog_only: bool = True,
                           pyaterochka_store: PyaterochkaStore | None = None,
                           zone: Literal["home", "pokra"] = "home",
                           budget_seconds: int = 180, max_requests: int = 300,
                           purpose: Literal["general", "daily", "sweets", "gifts"] = "general",
                           dixy_store_id: DixyStoreId | None = None) -> dict:
    """Поиск продукта по цене, КБЖУ или вместе в выбранной зоне.
    Сначала подтверждённые предложения в 3 км, затем доставка. КБЖУ на 100 г/мл.
    pyaterochka_store="nearby" сравнивает все известные магазины сети в радиусе. Для выбора одного магазина передайте его код.
    dixy_store_id ограничивает поиск «Дикси» одним филиалом в выбранном радиусе. Укажите dixy в sources.
    query — продукт, например «творог». nutrition: меньше калорий, больше белка и клетчатки.
    Неизвестная доставка не бесплатна; отсутствие клетчатки в данных не означает 0 г.
    Если поиск длится больше 15 секунд, ответ содержит job_id: продолжайте его
    инструментом get_grocery_search, не запуская повторный поиск.
    """
    ensure_server()
    payload = {"query": query, "mode": mode, "location": location_for(zone, radius_m).model_dump(), "limit": limit,
               "sources": sources, "min_protein": min_protein, "min_fiber": min_fiber, "max_kcal": max_kcal,
               "max_price_per_kg": max_price_per_kg, "exclude": exclude or [], "allow_loyalty": allow_loyalty,
               "quantity": quantity, "refresh": refresh, "verified_only": verified_only, "catalog_only": catalog_only, "pyaterochka_store": pyaterochka_store,
               "budget_seconds":budget_seconds,"max_requests":max_requests,"purpose":purpose}
    if dixy_store_id is not None:
        payload['dixy_store_id'] = dixy_store_id
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(BASE + "/api/search-jobs/start", json=payload)
        r.raise_for_status()
        return r.json()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def get_grocery_search(job_id: str, wait_seconds: float = 20) -> dict:
    """Продолжить поиск по job_id из search_groceries, без повторного запуска.
    Ждёт до 20 секунд. Полный результат приходит в обычном формате поиска;
    если работа ещё идёт, вернётся тот же job_id. Срок хранения — 15 минут.
    """
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        return {"status": "not_found", "message": "Неизвестный идентификатор поиска. Используйте job_id из search_groceries."}
    ensure_server()
    wait_seconds = max(0, min(wait_seconds, 20))
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(BASE + "/api/search-jobs/" + job_id, params={"wait_seconds": wait_seconds})
        r.raise_for_status()
        return r.json()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def recompare_grocery_search(search_id: str, mode: Literal["price", "nutrition", "balanced"] | None = None,
                                    quantity: int | None = None, allow_loyalty: bool | None = None,
                                    purpose: Literal["general", "daily", "sweets", "gifts"] | None = None) -> dict:
    """По явной просьбе пересчитать найденные товары без новых запросов к магазинам.
    search_id берётся из завершённого поиска (не job_id). Можно изменить количество,
    учёт карты и приоритет; прежние адрес, магазины, фильтры и время цен сохраняются.
    Доступно 5 минут от исходного поиска, без продления при пересчёте.
    Для свежих цен используйте search_groceries с refresh=true.
    """
    if len(search_id) != 32 or any(c not in "0123456789abcdef" for c in search_id):
        return {"status": "not_found", "message": "Нужен search_id из завершённого поиска."}
    ensure_server()
    payload = {key: value for key, value in {"mode": mode, "quantity": quantity, "allow_loyalty": allow_loyalty, "purpose": purpose}.items() if value is not None}
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(BASE + "/api/search/" + search_id + "/recompare", json=payload)
        if r.status_code == 404:
            return {"status": "not_found", "message": r.json()["detail"]}
        if r.status_code == 422:
            return {"status": "rejected", "message": "Проверьте приоритет и количество: от 1 до 100 упаковок."}
        r.raise_for_status()
        return r.json()


async def submit_browser_grocery_results(search_id: str, observation: dict) -> dict:
    """Добавить живые данные браузера к поиску моложе 5 минут.
    Сначала реально прочитать официальный сайт и выбранный домашний адрес.
    observation: source,query,selected_address(только дом),page_url,captured_at,
    fulfillment_evidence,products; screenshot_path необязателен.
    products: id,name,url,price_rub,amount,amount_unit(g/ml/piece/unknown),
    price_basis(package/kg/liter/piece),available(bool/null),availability_evidence,
    requires_loyalty,nutrition с явной basis100g/100ml/unknown.
    notes: видимые оговорки. Чижик: stock_visibility_verified и
    stock_visibility_evidence после реального доступа к остаткам; иначе available=null.
    При отсутствии подходящих товаров: products=[] и no_matches_evidence.
    Ozon: только Fresh с miniapp=supermarket. Не использовать старые снимки,
    не передавать квартиру, телефон, cookies, токены или сведения об аккаунте.
    Дополняет текущий результат без повторного запроса остальных магазинов.
    """
    ensure_server()
    if len(search_id) != 32 or any(c not in "0123456789abcdef" for c in search_id):
        return {"status": "rejected", "message": "Нужен search_id из текущего результата поиска."}
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(BASE + "/api/search/" + search_id + "/browser-results", json=observation)
        if r.status_code == 422:
            return {"status": "rejected", "message": r.json().get("detail", "Наблюдение отклонено")}
        r.raise_for_status()
        return r.json()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def submit_catalog_grocery_results(search_id: str, observations: list[dict]) -> dict:
    """Добавить к поиску свежий каталог из скрытой вкладки, без управления рабочим столом.
    Один пакет — одна сеть, все её выбранные точки. Все данные реально прочитаны
    за последние 5 минут. source,query,scope(store/delivery),selected_address либо
    selected_store(id,name,address,latitude,longitude),page_url,captured_at,
    context_evidence,products,truncated. Если ID берётся из районного реестра карты,
    укажите store_identity_basis="mapped_address"; сеть/ID/адрес/координаты будут сверены. Товар: id,name,url,price_rub,amount,
    amount_unit(g/ml/piece/unknown),availability_evidence, nutrition с basis100g/100ml.
    Пустой список требует no_matches_evidence. Ozon только miniapp=supermarket.
    Не передавать секреты или аккаунтные данные. Наличие не гарантируется.
    Пакет заменяет предыдущую выдачу этой сети; остальные источники не перечитываются.
    """
    ensure_server()
    if len(search_id) != 32 or any(c not in "0123456789abcdef" for c in search_id):
        return {"status": "rejected", "message": "Нужен search_id текущего поиска."}
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(BASE + '/api/search/' + search_id + '/catalog-results', json=observations)
        if response.status_code == 422:
            return {"status": "rejected", "message": response.json().get("detail")}
        response.raise_for_status()
        return response.json()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def nearby_grocery_stores() -> dict:
    """Найденные магазины в 1 км от дома; карта не доказывает актуальный каталог.
    Возвращает адреса, расстояния, источники карты и отдельные статусы подключения.
    """
    ensure_server()
    async with httpx.AsyncClient(timeout=5) as client:
        return (await client.get(BASE + '/api/nearby-stores')).json()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def grocery_sources() -> list[dict]:
    """Подключённые магазины, последние проверки и причины отсутствия остальных."""
    ensure_server()
    async with httpx.AsyncClient(timeout=5) as c:
        return (await c.get(BASE + "/api/sources")).json()


async def open_store_login(source: str) -> dict:
    """По просьбе пользователя открыть отдельное локальное окно входа магазина.
    Телефон, пароль и SMS-код пользователь вводит самостоятельно в браузере.
    """
    ensure_server()
    async with httpx.AsyncClient(timeout=45) as c:
        r = await c.post(BASE + "/api/login/" + source)
        r.raise_for_status()
        return r.json()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def release_grocery_browsers() -> dict:
    """По просьбе пользователя закрыть окна магазинов этого сервера и освободить
    память, сохранив входы. Пользовательские приложения/Safari не закрываются.
    Активный поиск не прерывается; следующий поиск откроет нужные профили снова.
    """
    ensure_server()
    async with httpx.AsyncClient(timeout=30) as c:
        response = await c.post(BASE + "/api/release-browsers")
        response.raise_for_status()
        return response.json()


from .extra_tools import install as install_extra_tools
install_extra_tools(mcp, ensure_server)


if __name__ == "__main__":
    mcp.run()
