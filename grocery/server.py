from __future__ import annotations

import argparse
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import ValidationError

from .browser_results import BrowserObservation, validate_observation
from .engine import Engine
from .background_catalog import validate_background_batch
from .nearby import nearby_inventory, nearby_html
from .coverage import coverage_inventory, coverage_html
from .jobs import AttemptKey, SearchJobs
from .models import DixyStoreId, PyaterochkaStore, Location, RecompareRequest, SearchLimit, SearchRequest, DealsRequest
from .deals import collect
from .walking import walk, WalkRequest
from .zones import ZONES, location_for
from .product_review import review
from .transport import SITES
from .providers import SOURCE_CATALOG

for logger_name in ("httpx", "httpcore"):
    logging.getLogger(logger_name).setLevel(logging.WARNING)

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".runtime"
engine = Engine(RUNTIME)
async def dispatch_search(request):
    return await collect(engine, request) if isinstance(request, DealsRequest) else await engine.search(request)

jobs = SearchJobs(dispatch_search, diagnostics_path=RUNTIME/'job-errors.json',storage_path=RUNTIME/'search-jobs.sqlite3')
mcp = FastMCP("grocery-finder", instructions="Background API/MCP execution only. Never use computer use, manual browser supplements, visible windows, native apps, desktop attachment or focus changes. Reviewed isolated headless workers may run where configured; missing or blocked connectors stay unavailable. Only freshly observed selected-store/address catalogs may be submitted; unavailable sources stay unavailable. Never automatically create connectors or call paid models. Read-only comparison of grocery offers near the configured home address. Always report source coverage, availability uncertainty, price units and unknown delivery charges. Never call an unconfirmed catalog offer available at the home address. Nutrition scores are preference scores, not medical advice.", stateless_http=True, json_response=True, streamable_http_path="/")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def search_groceries(query: str, mode: Literal["price", "nutrition", "balanced"] = "balanced",
                           radius_m: int | None = None, limit: SearchLimit = 12, sources: list[str] | None = None,
                           min_protein: float | None = None, min_fiber: float | None = None,
                           max_kcal: float | None = None, max_price_per_kg: float | None = None,
                           exclude: list[str] | None = None, refresh: bool = True, verified_only: bool = True,
                           allow_loyalty: bool = False, quantity: int = 1, catalog_only: bool = True,
                           pyaterochka_store: PyaterochkaStore | None = None,
                           zone: Literal["home", "pokra"] = "home",
                           budget_seconds: int = 180, max_requests: int = 300,
                           purpose: Literal["general", "daily", "sweets", "gifts"] = "general",
                           dixy_store_id: DixyStoreId | None = None) -> dict:
    """Искать продукты в настроенной зоне; при наличии доступны адресные каталоги доставки.

    pyaterochka_store="nearby" сравнивает все известные магазины сети в радиусе. Для выбора одного магазина передайте его код.
    dixy_store_id ограничивает поиск «Дикси» одним филиалом в выбранном радиусе. Укажите dixy в sources.
    query — название продукта, например «творог», «гречка», «куриная грудка».
    price — дешевле за кг/л; nutrition — меньше ккал, больше белка и клетчатки;
    balanced — цена + КБЖУ. Пределы КБЖУ — на 100 г/мл. Неизвестное не равно нулю.
    Ответ содержит отдельно подтверждённые предложения и кандидатов, для которых
    ещё нужно проверить наличие/адрес. В нём всегда указаны неответившие магазины.
    При длительном поиске приходит job_id: продолжайте get_grocery_search,
    не запускайте тот же поиск повторно.
    """
    return await jobs.start(SearchRequest(query=query, mode=mode, location=location_for(zone, radius_m), limit=limit,
                                           sources=sources, min_protein=min_protein, min_fiber=min_fiber, max_kcal=max_kcal,
                                           max_price_per_kg=max_price_per_kg, exclude=exclude or [], refresh=refresh,
                                           verified_only=verified_only, allow_loyalty=allow_loyalty, quantity=quantity, catalog_only=catalog_only, pyaterochka_store=pyaterochka_store,
                                           budget_seconds=budget_seconds,max_requests=max_requests,purpose=purpose,
                                           dixy_store_id=dixy_store_id))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def get_grocery_search(job_id: str, wait_seconds: float = 20) -> dict:
    """Получить продолжающийся поиск по job_id из search_groceries.
    Ждёт до 20 секунд, возвращает полный результат или тот же job_id.
    Не запускает поиск повторно. Срок хранения — 15 минут.
    """
    return await jobs.poll(job_id, wait_seconds=wait_seconds)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def recompare_grocery_search(search_id: str, mode: Literal["price", "nutrition", "balanced"] | None = None,
                                    quantity: int | None = None, allow_loyalty: bool | None = None,
                                    purpose: Literal["general", "daily", "sweets", "gifts"] | None = None) -> dict:
    """Пересчитать уже найденные товары без обращений к магазинам и платным моделям.
    Только по явной просьбе использовать полученные цены: обычный поиск остаётся свежим.
    Нужен search_id из завершённого поиска, не job_id. Можно поменять приоритет,
    количество или учёт карты; прочие фильтры, запрос и адрес сохраняются.
    Исходные observed_at и срок хранения (5 минут) не обновляются.
    """
    try:
        return engine.recompare(search_id, RecompareRequest(mode=mode, quantity=quantity, allow_loyalty=allow_loyalty, purpose=purpose))
    except ValidationError:
        return {"status": "rejected", "message": "Проверьте приоритет и количество: от 1 до 100 упаковок."}
    except ValueError as e:
        return {"status": "not_found", "message": str(e)}


async def ingest_browser_result(search_id: str, observation: dict) -> dict:
    try:
        parsed = BrowserObservation.model_validate(observation)
    except ValidationError:
        raise ValueError("Неверный формат наблюдения. Передавайте только поля схемы, без аккаунтных данных и секретов.") from None
    request = engine.get_search_request(search_id)
    result = validate_observation(parsed, request, SOURCE_CATALOG, workspace=ROOT.parent.parent)
    return await engine.replace_browser_source(search_id, result)


async def submit_browser_grocery_results(search_id: str, observation: dict) -> dict:
    """Добавить живое чтение агентом из обычного браузера к поиску моложе пяти минут.

    Выполнять только после фактического просмотра официального сайта, выбранного
    адреса доставки и товаров. Не использовать поисковый индекс или старые файлы.
    observation: source, query, selected_address (только дом), page_url,
    captured_at (ISO с часовым поясом), fulfillment_evidence, products.
    products: id,name,url,price_rub,amount,amount_unit (g/ml/piece/unknown),
    price_basis(package/kg/liter/piece), available(bool/null),
    availability_evidence, requires_loyalty, nutrition с явной basis100g/100ml.
    notes — необязательные видимые оговорки к товару. Для Чижика нужны
    stock_visibility_verified=true и stock_visibility_evidence после реального
    входа и открытия актуальных остатков; иначе available=null.
    Если подходящих товаров нет, products=[] с видимым no_matches_evidence.
    screenshot_path необязателен, только очищенный от частных данных снимок.
    Не присылайте cookies, телефоны, квартиру, токены, детали аккаунта/заказов.
    Ozon требует страницу Fresh с miniapp=supermarket. Не выдумывать остатки,
    тариф доставки или отсутствующие КБЖУ. Остальные источники не перечитываются.
    """
    try:
        return await ingest_browser_result(search_id, observation)
    except ValueError as e:
        return {"status": "rejected", "message": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def submit_catalog_grocery_results(search_id: str, observations: list[dict]) -> dict:
    """Дополнить текущий поиск свежим каталогом, прочитанным в СКРЫТОЙ вкладке.

    Не открывает браузер и не вызывает модель. Только реально прочитанные за последние
    5 минут данные официального сайта. Один пакет — одна сеть, можно несколько точек.
    Поля наблюдения: source,query,scope(store/delivery),selected_address либо
    selected_store(id,name,address,latitude,longitude),page_url,captured_at,
    context_evidence,products,truncated. Если ID берётся из районного реестра карты,
    укажите store_identity_basis="mapped_address"; сеть/ID/адрес/координаты будут сверены. products: id,name,url,price_rub,amount,
    amount_unit(g/ml/piece/unknown),availability_evidence, nutrition с явной basis.
    Наличие по умолчанию неизвестно; отсутствие цены не превращать в ноль.
    Пустой результат требует no_matches_evidence. Ozon — miniapp=supermarket.
    Никаких cookies, токенов, телефона, квартиры или сведений о заказах.
    Все точки сети присылать одним пакетом: он заменяет предыдущую выдачу этой сети.
    """
    try:
        request = engine.get_search_request(search_id)
        result = validate_background_batch(observations, request, engine.catalog)
        return await engine.replace_browser_source(search_id, result)
    except ValueError as error:
        return {"status": "rejected", "message": str(error)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def nearby_grocery_stores() -> dict:
    """Найденные магазины в 3 км от дома, источники адресов и датированные проверки.
    Реестр карты — не гарантия работы торговой точки или наличия товаров.
    """
    return nearby_inventory(engine.sources())


@mcp.tool()
def grocery_sources() -> list[dict]:
    """Подключённые магазины, последние результаты проверки и причины отсутствия остальных."""
    return engine.sources()


async def open_store_login(source: str) -> dict:
    """По просьбе пользователя открыть локальное окно входа магазина.
    Пользователь сам вводит телефон/пароль/код и выбирает адрес. Секреты не передаются модели.
    """
    return await engine.transport.login(source)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def release_grocery_browsers() -> dict:
    """По просьбе пользователя освободить память окон магазинов, сохранив входы.
    Закрывает только окна, созданные этим сервером, без пользовательского Safari.
    Активный поиск не прерывается. Следующий поиск откроет нужные профили снова.
    """
    if engine.search_lock.locked():
        return {"status": "busy", "message": "Сначала дождитесь завершения текущего поиска."}
    async with engine.search_lock:
        return await engine.transport.release_browsers()


@asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        wishlist_jobs.recover()
        app.state.cursor_jobs.recover()
        yield
    await jobs.close()
    await product_jobs.close()
    await wishlist_jobs.close()
    await promotion_jobs.close()
    await app.state.shopping_refresh_jobs.close()
    await app.state.cursor_jobs.close()
    await app.state.fallback_jobs.close()
    await app.state.item_review_jobs.close()
    await engine.transport.close()


app = FastAPI(title="Продукты рядом", version="0.1.0", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])


@app.middleware("http")
async def same_origin(request: Request, call_next):
    origin = request.headers.get("origin")
    # A local file may transfer only its own signed report selection. No general
    # null-origin API access; this capability cannot read data or place orders.
    parts=request.url.path.strip('/').split('/')
    local_import=(origin=='null' and request.method in {'POST','OPTIONS'} and len(parts)==5
        and parts[:3]==['api','wishlist','import'] and hasattr(app.state,'wishlist')
        and app.state.wishlist.valid_token(parts[3],parts[4]))
    if local_import:
        response=await call_next(request)
        response.headers.update({'Access-Control-Allow-Origin':'null','Access-Control-Allow-Methods':'POST, OPTIONS',
            'Access-Control-Allow-Headers':'Content-Type','Access-Control-Allow-Private-Network':'true','Vary':'Origin'})
        return response
    if origin and origin not in {"http://127.0.0.1:8847", "http://localhost:8847"}:
        return JSONResponse({"detail": "Запрос с постороннего сайта отклонён"}, status_code=403)
    return await call_next(request)


@app.get("/health")
def health():
    return {"ok": True, "service": "grocery-finder", "read_only": True, "execution_mode": "background", "interactive_browser_enabled": False, "legacy_browser_workers_enabled": engine.transport.browser_enabled}


@app.get("/reports/{filename}", response_class=HTMLResponse)
def saved_report(filename: str):
    directory = (ROOT / "reports").resolve()
    path = (directory / filename).resolve()
    if path.parent != directory or path.suffix not in {".html", ".pdf"} or not path.is_file():
        raise HTTPException(status_code=404, detail="Подборка не найдена")
    if path.suffix == ".pdf":
        return FileResponse(path, media_type="application/pdf", headers={"Cache-Control": "no-store"})
    page=path.read_text()
    if '<!--wishlist-routes-->' in page:
        from .wish_walk import render
        snapshot=json.loads(path.with_suffix('.walk.json').read_text())
        page=render(page,snapshot,app.state.wishlist.selected())
    bridge='<script src="/selection-compat.js"></script>'
    page=page.replace('<script>',bridge+'<script>',1)
    if filename in {'walk-selected-2026-11-16.html','walk-photo-guide-2026-11-16.html'}:
        from fastapi.responses import RedirectResponse
        return RedirectResponse('/lists/walk-2026-11-16-selected?view='+('photos' if 'photo' in filename else 'table'),status_code=307)
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})

@app.get('/selection-compat.js')
def selection_compat():
    return Response((ROOT/'grocery'/'selection-compat.js').read_text(),media_type='text/javascript',headers={'Cache-Control':'no-store'})


@app.get("/api/sources")
def sources():
    return engine.sources()


@app.get('/api/zones')
def zones():
    return ZONES


@app.post('/api/deals-jobs/start')
async def start_deals(req: DealsRequest, wait_seconds: float = Query(default=15, ge=0, le=20), attempt_key:AttemptKey=None):
    return await jobs.start_http(req, wait_seconds=wait_seconds, attempt_key=attempt_key)


@app.post('/api/search/{search_id}/walk')
async def search_walk(search_id: str, req: WalkRequest):
    try:
        return await walk(engine, search_id, req)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get('/api/search/{search_id}/product')
def product_details(search_id: str, source: str, offer_id: str,
                    store_id: str | None = None, sales_channel: str | None = None):
    try:
        snapshot = engine._get_snapshot(search_id)
        from .preferences import EXCLUDED_SOURCES, EXCLUDED_SALES_CHANNELS
        items = [o for r in snapshot.results for o in r.offers if o.source == source and o.id == offer_id
                 and source not in EXCLUDED_SOURCES and o.sales_channel not in EXCLUDED_SALES_CHANNELS
                 and (store_id is None or o.store is not None and o.store.id == store_id)
                 and (sales_channel is None or o.sales_channel == sales_channel)]
        if not items: raise ValueError('Товар не найден в разрешённых результатах этого поиска.')
        if len(items) > 1 and (store_id is not None or sales_channel is not None):
            raise HTTPException(409, 'Найдено несколько карточек. Уточните филиал и канал цены.')
        evidence = snapshot.reviews.get((source, offer_id))
        from .catalog_labels import apply_product_labels, supports_product_fields
        offer = items[0]
        if supports_product_fields(offer.source, offer.sales_channel):
            offer = apply_product_labels(engine.transport.runtime, [offer])[0]
        from .offer_state import catalog_availability_observation
        product = offer.model_dump()
        result = {'product': product, 'ingredients_status': 'observed' if offer.ingredients else 'unknown',
                'reviews_status': evidence['status'] if evidence else 'not_requested',
                'reviews': evidence.get('reviews', []) if evidence else [], 'review_evidence': evidence,
                'note': 'Состав показан только при наличии в источнике. Отзывы читаются отдельно по запросу; цена не доказывает качество.'}
        if nutrition_evidence := offer.metrics.get('nutrition_evidence'):
            result['nutrition_evidence'] = nutrition_evidence
        if status := catalog_availability_observation(product):
            result['catalog_availability'] = status
        return result
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


@app.post('/api/search/{search_id}/review')
async def review_product(search_id: str, source: str, offer_id: str):
    try:
        return await review(engine, search_id, source, offer_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


@app.get("/api/coverage")
def coverage():
    return coverage_inventory(engine.sources(), observations=engine.coverage_journal.data, runtime=engine.transport.runtime)


@app.get("/coverage", response_class=HTMLResponse)
def coverage_page():
    return HTMLResponse(coverage_html(engine.sources(), observations=engine.coverage_journal.data,
                                      runtime=engine.transport.runtime),
                        headers={"Cache-Control":"no-store"})


@app.get("/nearby", response_class=HTMLResponse)
def nearby_page():
    return HTMLResponse(nearby_html(), headers={"Cache-Control": "no-store"})


@app.get("/api/nearby-stores")
def nearby_stores():
    return nearby_grocery_stores()


@app.post("/api/search/{search_id}/catalog-results")
async def catalog_results(search_id: str, request: Request):
    body = await request.body()
    if len(body) > 256000:
        raise HTTPException(status_code=413, detail="Наблюдение слишком большое")
    import json
    try:
        observations = json.loads(body)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Нужен список наблюдений") from None
    result = await submit_catalog_grocery_results(search_id, observations)
    if result.get("status") == "rejected":
        raise HTTPException(status_code=422, detail=result["message"])
    return result


@app.get("/api/latest-search")
def latest_search():
    try:
        return engine.latest_search_result()
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None


@app.post("/api/search")
async def search(req: SearchRequest):
    try:
        engine._requested_sources(req)
        result=await jobs.start(req,wait_seconds=20)
        while result.get('status')=='running':
            result=await jobs.poll(result['job_id'],wait_seconds=20)
        return result
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@app.post("/api/search-jobs/start")
async def start_search_job(req: SearchRequest, wait_seconds: float = Query(default=15, ge=0, le=20),
                           attempt_key: AttemptKey = None):
    return await jobs.start_http(req, wait_seconds=wait_seconds, attempt_key=attempt_key)


@app.get("/api/search-jobs/{job_id}")
async def get_search_job(job_id: str, wait_seconds: float = Query(default=20, ge=0, le=20)):
    return await jobs.poll(job_id, wait_seconds=wait_seconds)


@app.post("/api/search/{search_id}/browser-results")
async def browser_results(search_id: str, request: Request):
    # Parse explicitly so a validation error cannot echo unexpected private data.
    body = await request.body()
    if len(body) > 256000:
        raise HTTPException(status_code=413, detail="Наблюдение слишком большое")
    try:
        import json
        observation = json.loads(body)
        return await ingest_browser_result(search_id, observation)
    except (ValueError, TypeError) as e:
        if isinstance(e, ValueError) and not isinstance(e, json.JSONDecodeError):
            detail = str(e)
        else:
            detail = "Нужен корректный объект наблюдения"
        raise HTTPException(status_code=422, detail=detail) from None


@app.get("/api/search/{search_id}")
def current_search(search_id: str):
    try:
        return engine.get_search_result(search_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None


@app.post("/api/search/{search_id}/recompare")
async def recompare_search(search_id: str, changes: RecompareRequest):
    try:
        return engine.recompare(search_id, changes)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None


@app.get("/api/search/{search_id}/catalog-prices")
def search_catalog_prices(search_id: str):
    try:
        return engine.get_search_catalog_prices(search_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None


@app.post("/api/login/{source}")
async def login(source: str):
    if source not in SITES:
        raise HTTPException(status_code=404, detail="Неизвестный магазин")
    return await engine.transport.login(source)


@app.post("/api/release-browsers")
async def release_browsers():
    return await release_grocery_browsers()


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse((ROOT / "grocery" / "index.html").read_text(), headers={"Cache-Control": "no-store"})


from .extra_tools import install as install_extra_tools
install_extra_tools(mcp)
from .shopping_api import install as install_shopping_routes
install_shopping_routes(app,engine,jobs)
from .live_product import install as install_live_product
product_jobs = install_live_product(app,engine)
from .wishlist import install as install_wishlist
wishlist_jobs = install_wishlist(app,engine)
from .list_workflow import install as install_list_workflow
list_media = install_list_workflow(app,engine)
from .promotion_scan import install as install_promotion_scan
promotion_jobs = install_promotion_scan(app,engine)
app.state.promotion_jobs = promotion_jobs


app.mount("/mcp", mcp.streamable_http_app())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stdio", action="store_true", help="MCP stdio instead of HTTP")
    args = parser.parse_args()
    if args.stdio:
        mcp.run(transport="stdio")
    else:
        import uvicorn
        uvicorn.run(app, host="127.0.0.1", port=8847, log_level="warning")


if __name__ == "__main__":
    main()
