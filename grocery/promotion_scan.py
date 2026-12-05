"""Read complete bounded promotion feeds instead of a few keyword searches.

Completeness here refers only to the published non-alcohol promotion feed.
It never establishes the full store assortment or physical inventory.
"""
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator
from .budget import current_budget
from .catalog_category_audit import CatalogCategoryAuditRequest, SnapshotId, reconcile_category
from .edadeal import EdadealStoreReader, BRANCHES, RETAILER
from .jobs import AttemptKey, SearchJobs
from .models import SearchRequest, SourceResult, Store, now
from .normalize import distance

NAMES = {'dixy': 'Дикси', 'perekrestok': 'Перекрёсток', 'pyaterochka': 'Пятёрочка',
         'chizhik': 'Чижик', 'yarche': 'Ярче!', 'avoska': 'Авоська',
         'avokado': 'Авокадо', 'dobryninsky': 'Добрынинский', 'bristol': 'Бристоль'}


class SnapshotFieldReuseRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    donor_snapshot_id: SnapshotId


class SnapshotGalleryPhoto(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sku: str = Field(pattern=r'^[0-9]{2,14}$')
    position: int = Field(ge=1, strict=True)


class PromotionScanRequest(SearchRequest):
    source: Literal['magnit', 'dixy', 'perekrestok', 'pyaterochka', 'chizhik', 'yarche', 'avoska', 'avokado', 'dobryninsky', 'bristol']
    query: str = 'Каталог опубликованных акций'
    per_source_limit: int = Field(default=80, ge=10, le=80)
    max_pages: int = Field(default=12, ge=1, le=20)
    store_ids: list[str] = Field(default_factory=list, max_length=100)
    skip_store_ids: list[str] = Field(default_factory=list, max_length=100)
    segment_uuid: str | None = Field(default=None, pattern=r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
    store_offset: int = Field(default=0, ge=0)
    page_offset: int = Field(default=0, ge=0)
    record_snapshot: bool = False
    snapshot_sort: Literal['price', 'popularity'] = 'price'
    snapshot_category_id: int | None = Field(default=None, gt=0, strict=True)
    snapshot_category_batch: list[Annotated[int, Field(gt=0, strict=True)]] = Field(default_factory=list, max_length=8)
    snapshot_next_categories: int = Field(default=0, ge=0, le=8, strict=True)
    snapshot_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    snapshot_detail_limit: int = Field(default=0, ge=0, le=20)
    snapshot_automatic_details: bool = False
    snapshot_retry_details: bool = False
    snapshot_verify_photos: bool = False
    snapshot_quantity_prices_only: bool = False
    snapshot_gallery_photo: SnapshotGalleryPhoto | None = None
    snapshot_gallery_batch: list[SnapshotGalleryPhoto] = Field(default_factory=list, max_length=8)
    max_stores: int = Field(default=100, ge=1, le=100)
    budget_seconds: int = Field(default=180, ge=20, le=300)
    max_requests: int = Field(default=300, ge=1, le=1000)

    @model_serializer(mode='wrap')
    def serialize_batch(self, handler):
        data = handler(self)
        if not self.snapshot_category_batch:
            data.pop('snapshot_category_batch', None)
        if not self.snapshot_next_categories:
            data.pop('snapshot_next_categories', None)
        if not self.snapshot_automatic_details:
            data.pop('snapshot_automatic_details', None)
        if not self.snapshot_quantity_prices_only:
            data.pop('snapshot_quantity_prices_only', None)
        if not self.snapshot_gallery_batch:
            data.pop('snapshot_gallery_batch', None)
        return data

    @model_validator(mode='after')
    def single_page_context(self):
        if self.record_snapshot and (self.source != 'magnit' or len(self.store_ids) != 1 or self.store_offset):
            raise ValueError('Снимок поддерживается для одного точного магазина Магнита')
        if self.snapshot_category_id is not None and not self.record_snapshot:
            raise ValueError('Категория доступна только при записи снимка Магнита')
        if (self.snapshot_category_batch or self.snapshot_next_categories) and (
                not self.record_snapshot or self.snapshot_category_id is not None or self.snapshot_id
                or self.page_offset or self.snapshot_detail_limit or self.snapshot_gallery_photo or self.snapshot_gallery_batch
                or (self.snapshot_category_batch and self.snapshot_next_categories)
                or len(self.snapshot_category_batch) != len(set(self.snapshot_category_batch))):
            raise ValueError('Для партии Магнита укажи либо уникальные ID категорий, либо число следующих разделов без снимка или смещения')
        if self.snapshot_sort != 'price' and not self.record_snapshot:
            raise ValueError('Сортировка популярности доступна только для снимка')
        if ((self.snapshot_id and not self.record_snapshot)
            or (self.record_snapshot and self.page_offset and not self.snapshot_id)):
            raise ValueError('Для продолжения укажи сохранённый снимок')
        if self.snapshot_detail_limit and (not self.snapshot_id or self.page_offset):
            raise ValueError('Для чтения карточек укажи сохранённый снимок без смещения страницы')
        if self.snapshot_automatic_details and (self.snapshot_category_id is None or not self.snapshot_detail_limit
                or not self.snapshot_verify_photos or self.snapshot_retry_details or self.snapshot_quantity_prices_only):
            raise ValueError('Фоновая проверка карточек требует сохранённый раздел и проверку фотографий')
        if self.snapshot_retry_details and not self.snapshot_detail_limit:
            raise ValueError('Для повтора карточек укажи их лимит')
        if self.snapshot_verify_photos and not self.snapshot_detail_limit:
            raise ValueError('Для проверки фотографий укажи лимит карточек')
        if self.snapshot_quantity_prices_only and not self.snapshot_detail_limit:
            raise ValueError('Для проверки цен от количества укажи лимит карточек сохранённого снимка')
        if self.snapshot_gallery_photo and (not self.snapshot_id or self.page_offset or self.snapshot_detail_limit):
            raise ValueError('Для проверки ракурса укажи сохранённый снимок без смещения и пакетного чтения')
        if self.snapshot_gallery_batch and (
                not self.snapshot_id or self.page_offset or self.snapshot_detail_limit or self.snapshot_gallery_photo
                or len({(entry.sku,entry.position) for entry in self.snapshot_gallery_batch}) != len(self.snapshot_gallery_batch)):
            raise ValueError('Для партии фото укажи один сохранённый снимок и разные пары артикула и ракурса')
        if self.page_offset and len(self.store_ids) != 1:
            raise ValueError('Продолжение страниц требует одного точного магазина')
        if self.skip_store_ids and (self.source != 'magnit' or self.store_ids):
            raise ValueError('Пропуск филиалов доступен для общего обхода Магнита')
        if self.segment_uuid and self.source in {'magnit', 'bristol'}:
            raise ValueError('Категории издателя поддерживаются только для лент Едадила')
        if self.source == 'bristol' and self.page_offset % 24:
            raise ValueError('Страницы Бристоля содержат 24 товара; смещение должно быть кратно 24')
        return self


def branches(source, request, discovered=None):
    if source == 'pyaterochka':
        retailer = RETAILER
        rows = [{'id': code, 'shop_uuid': uid or (discovered or {}).get(code), 'address': 'Москва, ' + address,
                 'latitude': lat, 'longitude': lon} for code, (address, lat, lon, uid) in BRANCHES.items()]
    elif source == 'chizhik':
        from .chizhik import RETAILER as retailer, BRANCHES as rows_raw
        rows = [{'id': uid, 'shop_uuid': uid, 'address': address, 'latitude': lat, 'longitude': lon}
                for uid, address, lat, lon in rows_raw]
    else:
        config = json.loads(Path(__file__).with_name('retail-promotions-stores.json').read_text())[source]
        retailer, rows = config['retailer_uuid'], config['stores']
    selected = []
    for row in rows:
        metres = distance(request.location.latitude, request.location.longitude, row['latitude'], row['longitude'])
        if metres > request.location.radius_m or request.store_ids and row['id'] not in request.store_ids:
            continue
        selected.append((Store(id=row['id'], name=NAMES[source], address=row['address'],
                               latitude=row['latitude'], longitude=row['longitude'], distance_m=metres), None if row.get('mapping_issue') else row.get('shop_uuid')))
    return retailer, sorted(selected, key=lambda pair: (pair[0].distance_m, pair[0].id))


def save_report(runtime, source, report):
    path = Path(runtime) / ('promotion-scan-' + source + '.json')
    temp = path.with_suffix('.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as out:
        json.dump(report, out, ensure_ascii=False)
    temp.replace(path)


async def scan(engine, request):
    if request.source == 'magnit':
        from .magnit_scan import scan_magnit
        return await scan_magnit(engine,request)
    if request.source == 'bristol':
        return await scan_bristol(engine, request)
    reader = EdadealStoreReader(engine.transport)
    discovered = None
    if request.source == 'pyaterochka':
        from .edadeal import Edadeal
        discovered = Edadeal(engine.transport).discovered
    retailer, candidates = branches(request.source, request, discovered)
    checks, offers, stores = [], [], []
    stop = None
    next_store = request.store_offset
    deadline = time.monotonic() + request.budget_seconds - 5
    async with engine.search_lock:
        # Each page remains branch-scoped and independently verifies its filters.
        for index, (store, uid) in enumerate(candidates[request.store_offset:request.store_offset + request.max_stores], request.store_offset):
            remaining = deadline - time.monotonic()
            budget = current_budget.get()
            if remaining <= 1 or budget and budget.exhausted:
                stop = 'budget'
                break
            check = {'store_id': store.id, 'address': store.address, 'distance_m': store.distance_m,
                     'sales_channel': 'edadeal', 'state': 'unmapped', 'observed_at': now()}
            stores.append(store)
            if uid:
                try:
                    result = await asyncio.wait_for(reader.read_store_catalog(request, store.id, uid, store.address,
                        retailer=retailer, source=request.source, store_name=NAMES[request.source], scan=True,
                        start_offset=request.page_offset, max_pages=request.max_pages,
                        segment_uuid=request.segment_uuid), remaining)
                    offers.extend(result.offers)
                    state = 'unavailable' if not result.browser_evidence.get('catalog_scan') else 'offers' if any(not o.price_is_reference_only for o in result.offers) else 'prices_hidden' if result.offers else 'no_matches'
                    check.update(state=state,
                                 scan=result.browser_evidence.get('catalog_scan'), observed_at=result.observed_at)
                    stores[-1] = result.stores[0] if result.stores else store
                except Exception as error:
                    check.update(state='unavailable', error=type(error).__name__)
            checks.append(check)
            next_store = index + 1
        for store, _ in candidates[next_store:]:
            checks.append({'store_id': store.id, 'address': store.address, 'distance_m': store.distance_m,
                           'sales_channel': 'edadeal', 'state': 'not_checked', 'observed_at': now()})
            stores.append(store)
        has_pages = any(c.get('scan') for c in checks)
        result = SourceResult(source=request.source, status='partial' if has_pages else 'error' if candidates else 'unsupported_region', offers=offers, stores=stores,
            observed_at=now(), truncated=True, read_method='api' if has_pages else 'access_check',
            browser_evidence={'catalog_channel': 'edadeal', 'scope': 'published_promotions', 'branches': checks},
            message='Адресные ленты опубликованных акций без поиска по словам. Это не полный ассортимент магазина; без алкоголя, остатки неизвестны.')
        engine.coverage_journal.record(request, result)
        engine.price_history.record(request, result)
    report = {'status': 'complete', 'source': request.source, 'sales_channel': 'edadeal',
        'scope': 'published_promotions', 'full_assortment': False, 'full_market': False,
        'known_branches': len(candidates), 'branches_checked': sum(c['state'] not in {'unmapped', 'not_checked'} for c in checks),
        'branches_with_prices': sum(c['state'] == 'offers' for c in checks),
        'completed_promotion_feeds': sum(bool((c.get('scan') or {}).get('complete')) for c in checks),
        'payable_offers': sum(not o.price_is_reference_only for o in offers),
        'future_rows': sum((c.get('scan') or {}).get('future_rows', 0) for c in checks),
        'next_store_offset': next_store if next_store < len(candidates) else None,
        'stop_reason': stop, 'branches': checks, 'offers': [o.model_dump() for o in offers], 'observed_at': now()}
    save_report(engine.transport.runtime, request.source, report)
    return report


async def scan_bristol(engine, request):
    from .bristol import BristolPromotions
    async with engine.search_lock:
        result = await BristolPromotions(engine.transport).search(request)
        engine.coverage_journal.record(request, result)
        engine.price_history.record(request, result)
    evidence = result.browser_evidence
    checks = evidence.get('branches', [])
    report = {'status': 'complete', 'source': 'bristol', 'sales_channel': 'direct',
        'scope': 'published_promotions', 'full_assortment': False, 'full_market': False,
        'source_status': result.status, 'message': result.message,
        'known_branches': evidence.get('known_branches', 0),
        'branches_checked': sum(c['state'] != 'not_checked' for c in checks),
        'branches_with_prices': sum(bool((c.get('scan') or {}).get('payable_offers')) for c in checks),
        'completed_promotion_feeds': sum(bool((c.get('scan') or {}).get('complete')) for c in checks),
        'payable_offers': len(result.offers), 'future_rows': 0,
        'next_store_offset': evidence.get('next_store_offset'),
        'stop_reason': evidence.get('stop_reason') or (result.error_code if result.status not in {'ok','partial'} else None),
        'branches': checks, 'offers': [o.model_dump() for o in result.offers], 'observed_at': result.observed_at}
    save_report(engine.transport.runtime, request.source, report)
    return report


def install(app, engine):
    jobs = SearchJobs(lambda req: scan(engine, req), capacity=1, ttl_seconds=900,storage_path=engine.transport.runtime/'promotion-jobs.sqlite3')

    @app.post('/api/promotion-scan-jobs/start')
    async def start(request: PromotionScanRequest, attempt_key:AttemptKey=None):
        result = await jobs.start_http(request, attempt_key=attempt_key)
        if result.get('status') == 'running':
            result.pop('next_tool', None)
            result['poll_url'] = '/api/promotion-scan-jobs/' + result['job_id']
            result['message'] = 'Чтение лент идёт в фоне. Продолжение по poll_url; новый обход запускать не нужно.'
        return result

    @app.get('/api/promotion-scan-jobs/{job_id}')
    async def poll(job_id: str):
        return await jobs.poll(job_id, wait_seconds=5)

    @app.get('/api/promotion-scans')
    async def reports():
        found = []
        for path in sorted(engine.transport.runtime.glob('promotion-scan-*.json')):
            try:
                data = json.loads(path.read_text())
                data.pop('offers', None)
                found.append(data)
            except (OSError, ValueError):
                pass
        return {'sources': found, 'full_assortment': False}

    from .catalog_generations import CatalogGenerations
    from .deep_catalog import CatalogSnapshots, PRICE_MAX_AGE_SECONDS, STOCK_MAX_AGE_SECONDS
    from fastapi import HTTPException, Path as ApiPath, Query

    @app.get('/api/coverage-signals')
    def coverage_signals(include_resolved: bool = False):
        from .coverage_journal import load_journal
        from .coverage_signals import report
        runtime = engine.transport.runtime
        return report(runtime/'catalog-progress.sqlite3', load_journal(runtime/'coverage-observations.json'),
                      include_resolved=include_resolved)

    @app.get('/api/catalog-snapshots/{snapshot_id}')
    async def snapshot(snapshot_id: str, sku: str | None = None, query: str | None = None,
                       price_max_age_seconds: int = Query(PRICE_MAX_AGE_SECONDS, ge=1, le=604800),
                       stock_max_age_seconds: int = Query(STOCK_MAX_AGE_SECONDS, ge=1, le=604800)):
        from .catalog_progress import CatalogProgress
        if query is not None and not 2 <= len(query) <= 150:
            raise HTTPException(422, 'Некорректный запрос для трассировки')
        snapshots = CatalogSnapshots(CatalogProgress(engine.transport.runtime).path)
        try:
            snapshots.context(snapshot_id)
        except ValueError:
            raise HTTPException(404, 'Снимок не найден') from None
        options = dict(price_max_age_seconds=price_max_age_seconds, stock_max_age_seconds=stock_max_age_seconds)
        reading = snapshots.trace(snapshot_id, sku, query, **options) if sku else snapshots.manifest(snapshot_id, **options)
        return reading | CatalogGenerations(snapshots).status(snapshot_id, sku)

    @app.get('/api/catalog-tree-coverage/magnit/{store_id}')
    def catalog_tree_coverage(store_id: str = ApiPath(pattern=r'^[0-9]{1,14}$')):
        from .magnit_tree_evidence import tree_progress

        path = engine.transport.runtime / 'catalog-progress.sqlite3'
        if path.is_file():
            result = tree_progress(CatalogSnapshots(path, read_only=True), store_id)
            if result is not None:
                return result
        raise HTTPException(404, 'Сохранённое меню филиала не найдено')

    @app.post('/api/catalog-snapshots/{snapshot_id}/field-reuse')
    def field_reuse(snapshot_id: SnapshotId, request: SnapshotFieldReuseRequest):
        from .magnit_listing_fields import link_listing_fields

        path = engine.transport.runtime / 'catalog-progress.sqlite3'
        if not path.is_file():
            raise HTTPException(404, 'Снимок не найден')
        try:
            return link_listing_fields(CatalogSnapshots(path), snapshot_id, request.donor_snapshot_id)
        except ValueError as error:
            raise HTTPException(404 if str(error) == 'snapshot_unknown' else 422, str(error)) from None

    @app.post('/api/catalog-category-audits')
    def category_audit(request: CatalogCategoryAuditRequest):
        snapshots = CatalogSnapshots(engine.transport.runtime/'catalog-progress.sqlite3', read_only=True)
        try:
            if request.link_verified_fields:
                from .catalog_category_fields import link_category_fields
                return link_category_fields(snapshots, request)
            return reconcile_category(snapshots, request)
        except ValueError as error:
            status = 404 if str(error)=='snapshot_unknown' else 422
            raise HTTPException(status, str(error)) from None

    return jobs
