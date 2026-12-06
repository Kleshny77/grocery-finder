from __future__ import annotations

import asyncio
import time
import uuid
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .access import access_failure
from .progress import current_progress
from .diagnostics import failure
from .coverage_journal import CoverageJournal
from .price_history import PriceHistory
from .retail_promotions import PerekrestokPromotions
from .models import RecompareRequest, SearchRequest, SourceResult, now
from .providers import PROVIDERS, SOURCE_CATALOG
from .ranking import rank, relevance
from .preferences import EXCLUDED_SALES_CHANNELS, EXCLUDED_SOURCES, EDA_EXCLUSION_REASON
from .pomerado import PomeradoCatalog
from .eda import EDA_PROVIDERS, MultiCatalog
from .edadeal import Edadeal
from .retail_promotions import DixyPromotions, DobryninskyPromotions
from .transport import NeedsLogin, NetworkBlocked, Transport, SITES


COUNT_FIELDS = ("matched_offer_count", "confirmed_nearby_offer_count", "confirmed_delivery_offer_count",
                "candidate_offer_count", "catalog_only_offer_count", "nearby_catalog_offer_count", "address_catalog_offer_count")
SUCCESS_STATUSES = {"ok", "partial"}
# Includes HTTP-first providers that can fall back to a full browser.
BROWSER_SEARCH_SOURCES = {"lavka", "metro", "spar", "magnit", "ozon_fresh", "pyaterochka", "perekrestok", "chizhik", "bristol", "krasnoe_beloe", "samokat"}
FAILURE_LABELS = {"network_blocked": "Сайт блокирует доступ", "needs_login": "Нужна авторизация фонового подключения",
                  "error": "Сейчас недоступен", "unsupported_region": "Адрес не поддерживается"}


def closed(info):
    return info.get("service_closed") is True or info.get("access_mode") == "closed"


def redirected(info):
    return bool(info.get("alias_of")) or info.get("access_mode") == "redirect"


def catalog_capable(info, provider_present, method=None):
    if info.get("excluded_by_user"):
        return False
    if method == "agent_browser" and info.get("background_web_supported") and not closed(info) and not redirected(info):
        return True
    return bool(provider_present and info.get("catalog_implemented") is True and not closed(info)
                and not redirected(info) and info.get("access_mode") != "access_guard")


def source_entry(info, check, *, provider_present, checked_in_search=None, requested=None):
    """An implemented access check is not an available product catalog."""
    info = {**info, "browser_assist": False, "login_supported": False, "execution_mode": "background"}
    if info.get("excluded_by_user"):
        check = None
    if check:
        check = dict(check)
        if check.get("data_age_seconds") is not None and check.get("checked_at"):
            try:
                saved = datetime.fromisoformat(check["checked_at"])
                check["data_age_seconds"] = round(check["data_age_seconds"] + max(0, (datetime.now(timezone.utc) - saved).total_seconds()), 3)
            except (ValueError, TypeError):
                pass
    capable = catalog_capable(info, provider_present, check.get("read_method") if check else None)
    counts = {field: check.get(field) if check else None for field in COUNT_FIELDS}
    status = check.get("status") if check else "not_checked"
    method = check.get("read_method") if check else None
    index_only = False
    unpriced_dixy_cards = False
    if info['id']=='dixy' and check and not check.get('offer_count') and status in SUCCESS_STATUSES:
        from .dixy import index_without_addressed_cards

        index_only = index_without_addressed_cards(check.get('browser_evidence',{}))
        unpriced_dixy_cards = not index_only and any(
            row.get('state')=='prices_unverified' for row in check.get('branch_checks',()))
    if info.get("excluded_by_user"):
        status = "disabled"
        state, label = "excluded_by_user", "Исключён из поиска пользователем"
    elif closed(info):
        state, label = "closed", "Интернет-магазин закрыт"
    elif redirected(info):
        state, label = "redirected", "Работает через другой магазин"
    elif status in FAILURE_LABELS:
        state, label = status, FAILURE_LABELS[status]
        if not capable:
            label += "; каталог не подключён"
    elif info.get('kind') == 'brand_reference' and check and status in SUCCESS_STATUSES:
        state, label = 'reference_only', 'Справочник производителя; цен магазинов нет'
    elif not capable:
        state = "access_only" if check and status in SUCCESS_STATUSES else "not_connected"
        label = "Сайт ответил; каталог не подключён" if state == "access_only" else "Каталог не подключён"
    elif index_only:
        state, label = 'prices_unverified', 'Индекс сети прочитан. Адресные карточки не подтверждены'
    elif unpriced_dixy_cards:
        state, label = 'prices_unverified', 'Адресные карточки прочитаны. Сопоставимые цены не подтверждены'
    elif method == "access_check" and info.get("agent_browser_primary"):
        state, label = "background_not_configured", "Фоновое подключение не настроено"
    elif method == "access_check":
        state, label = "access_only", "Сайт проверен; товары не получены"
    elif not check or status == "disabled":
        state, label = "not_checked", "Каталог ещё не проверен"
    elif counts["nearby_catalog_offer_count"]:
        state, label = "catalog_nearby_scoped", "Получен каталог магазина в радиусе"
    elif counts["address_catalog_offer_count"]:
        state, label = "catalog_address_scoped", "Получен каталог для выбранного адреса"
    elif (counts["confirmed_nearby_offer_count"] or 0) and (counts["confirmed_delivery_offer_count"] or 0):
        state, label = "confirmed_both", "Есть товары рядом и доставка по адресу"
    elif counts["confirmed_nearby_offer_count"]:
        state, label = "confirmed_nearby", "Есть товары с подтверждённым наличием рядом"
    elif counts["confirmed_delivery_offer_count"]:
        state, label = "confirmed_delivery", "Есть товары с доставкой по адресу"
    elif counts["candidate_offer_count"]:
        state, label = "catalog_only", "Есть каталог; наличие по адресу не подтверждено"
    elif status in SUCCESS_STATUSES and (check or {}).get("browser_evidence", {}).get("hidden_price_count"):
        state, label = "prices_hidden", "Каталог прочитан; точные цены подходящих предложений не раскрыты"
    elif status in SUCCESS_STATUSES and (check or {}).get("price_conflicts"):
        state, label = "price_conflict", "Расхождение цен — спорные предложения исключены"
    elif status in SUCCESS_STATUSES:
        state, label = "no_matches", "В этом поиске подходящих товаров не найдено"
    else:
        state, label = "unverified", "Данные требуют проверки"
    stale = bool(check and check.get("data_age_seconds") is not None and check["data_age_seconds"] > 600)
    if stale and capable and method != "access_check" and status in SUCCESS_STATUSES and not index_only:
        state, label = "stale", "Проверка устарела — нужен новый поиск"
    if not capable or method == "access_check" or status not in SUCCESS_STATUSES:
        counts = {field: None for field in COUNT_FIELDS}
    result = {**info, "source": info["id"], "status": status,
              "catalog_implemented": info.get("catalog_implemented") is True,
              "independent_catalog_source": capable, "readiness": state, "readiness_label": label,
              "catalog_received": bool(capable and method != "access_check" and status in SUCCESS_STATUSES and not index_only),
              "home_offers_verified": bool(not stale and ((counts["confirmed_nearby_offer_count"] or 0) + (counts["confirmed_delivery_offer_count"] or 0))),
              "data_stale": stale,
              "offer_count": check.get("offer_count") if check else None, **counts,
              "message": (check.get("message") if check else None) or info.get("reason", ""),
              "observed_at": check.get("observed_at") if check else None,
              "read_method": method, "last_check": check}
    if check:
        for field in ("elapsed_ms", "cache_hit", "data_age_seconds", "stores", "truncated", "checked_query", 'branch_checks', 'catalog_scope', 'assortment_complete', 'error_code',
                      "checked_address", "checked_radius_m", "browser_evidence", "price_conflicts"):
            if field in check:
                result[field] = check[field]
    if checked_in_search is not None:
        result["checked_in_search"] = checked_in_search
    if requested is not None:
        result["requested"] = requested
    return result


def nearby_audit_branches(sources, journal, location):
    from .coverage import branch_groups, coverage_inventory
    from .normalize import distance

    source_ids = {row['id'] for row in sources}
    inventory = coverage_inventory(sources, observations=journal)
    for (source, code), group in branch_groups(inventory['stores']).items():
        if source not in source_ids or any(row.get('goal_excluded_closed') for row in group):
            continue
        row = next(item for item in group if str(item['id']) == code)
        if row.get('latitude') is None or row.get('longitude') is None:
            continue
        if distance(location.latitude, location.longitude, row['latitude'], row['longitude']) > location.radius_m:
            continue
        yield dict(row, store_id=code, aliases=[str(item['id']) for item in group if str(item['id']) != code],
                   origin='osm' if code.startswith('osm:') else 'audit')


def same_audit_branch(store, branch):
    from .normalize import distance
    from .ranking import normalized_address

    address = normalized_address(store.get('address'))
    if not address or address != normalized_address(branch.get('address')):
        return False
    coordinates = [point.get(key) for point in (store, branch) for key in ('latitude', 'longitude')]
    return None not in coordinates and distance(*coordinates) <= 25


def comparison_gaps(sources, branches=()):
    named_inventory = {}
    for branch in branches:
        named_inventory.setdefault(branch['source'], []).append(branch)
    gaps = []
    for source in sources:
        if not source['requested'] or source.get('excluded_by_user'):
            continue
        checked = source.get('branch_checks', [])
        missing = [row for row in checked if row['state'] != 'prices_observed']
        checked_ids = {str(row['store']['id']) for row in checked}
        for branch in named_inventory.get(source['id'], ()):
            if checked_ids.intersection([branch['store_id'], *branch.get('aliases', [])]):
                continue
            if any(same_audit_branch(row['store'], branch) for row in checked):
                continue
            missing.append({'store':{'id':branch['store_id'], 'address':branch['address'], 'name':branch.get('name') or source.get('name')},
                            'state':'not_checked_registry', 'observed_at':None,
                            'directory_origin':branch['origin'], 'full_assortment_verified':False})
        reasons = []
        if source.get('data_stale'):
            reasons.append('stale')
        if not source['catalog_received']:
            reasons.append(source.get('error_code') or source['readiness'])
        elif source.get('catalog_scope') in {'published_promotions', 'published_district_promotions'}:
            reasons.append(source['catalog_scope'])
        elif source.get('truncated') or source.get('status') == 'partial':
            reasons.append('partial_query')
        elif not source.get('matched_offer_count'):
            reasons.append('no_comparable_offers')
        if missing or reasons:
            gaps.append({'source':source['id'], 'name':source.get('name') or source['id'],
                         'observed_at':source.get('observed_at'), 'message':source.get('message'),
                         'reasons':reasons, 'branches':missing})
    return {'scope':'query_results', 'expected_branch_count':None, 'category_coverage':'unknown',
            'sources':gaps, 'branch_count':sum(len(source['branches']) for source in gaps)}


@dataclass
class SearchSnapshot:
    request: SearchRequest
    results: list[SourceResult]
    created: float
    created_at: str
    recomputed_from: str | None = None
    reviews: dict = field(default_factory=dict)


class Engine:
    def __init__(self, runtime: Path):
        runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.transport = Transport(runtime)
        self.pomerado = PomeradoCatalog(runtime)
        self.catalog = self.pomerado.registry(SOURCE_CATALOG)
        self.providers = {p.id: p(self.transport) for p in PROVIDERS}
        for provider in EDA_PROVIDERS:
            eda = provider(self.transport)
            self.providers[provider.id] = MultiCatalog(provider.id, self.providers[provider.id], eda,
                Edadeal(self.transport) if provider.id == "pyaterochka" else
                PerekrestokPromotions(self.transport) if provider.id == 'perekrestok' else None)
        self.providers['dixy'] = MultiCatalog('dixy', self.providers['dixy'], None,
                                              DixyPromotions(self.transport))
        self.providers['dobryninsky'] = MultiCatalog('dobryninsky', self.providers['dobryninsky'], None,
                                                     DobryninskyPromotions(self.transport))
        for info in self.catalog:
            if info["id"] in {p.id for p in EDA_PROVIDERS} and info["id"] not in self.pomerado.configured:
                info.update(catalog_implemented=True, access_mode="api", agent_browser_primary=False,
                            kind="yandex_eda_api", sales_channel="yandex_eda", browser_assist=False,
                            reason="Фоновый каталог через API Яндекс Еды. Цены этого канала, не цены полки или прямого приложения X5.")
                if info["id"] in self.providers:
                    info.update(kind="multi_channel_api", sales_channel="multiple",
                                sales_channels=["direct", "yandex_eda"],
                                reason="Прямой каталог и отдельный канал Яндекс Еды. Способ получения и канал цены указываются у каждого товара.")
                if info["id"] == "pyaterochka":
                    info["sales_channels"] = ["direct", "edadeal", "yandex_eda"]
                    info["reason"] = "Прямой розничный API X5 через изолированный процесс без окон; Едадил и Яндекс Еда сохраняются как отдельные каналы цен."
                if info['id'] == 'perekrestok':
                    info['sales_channels'] = ['direct','edadeal','yandex_eda']
                if info['id'] == 'lenta':
                    info['sales_channels'] = ['lenta_online_pickup', 'yandex_eda']
        for info in self.catalog:
            channels = info.get("sales_channels", [info.get("sales_channel", "direct")])
            excluded = [channel for channel in channels if channel in EXCLUDED_SALES_CHANNELS]
            if excluded:
                info["excluded_sales_channels"] = excluded
                info["sales_channels"] = [channel for channel in channels if channel not in EXCLUDED_SALES_CHANNELS]
                if info["sales_channels"]:
                    info["sales_channel"] = info["sales_channels"][0] if len(info["sales_channels"]) == 1 else "multiple"
                    info["reason"] = "Прямой каталог сети; для Пятёрочки также отдельные цены Едадила. Канал Яндекс Еды исключён пользователем." if info["id"] == "pyaterochka" else "Прямой каталог сети. Канал Яндекс Еды исключён пользователем; адрес и наличие проверяются отдельно."
                else:
                    info.update(excluded_by_user=True, reason=EDA_EXCLUSION_REASON)
            if info["id"] in EXCLUDED_SOURCES:
                info.update(excluded_by_user=True, reason=EXCLUDED_SOURCES[info["id"]])
            if info['id'] == 'lenta':
                if reason := next((row.get('reason') for row in SOURCE_CATALOG if row['id'] == 'lenta'), None):
                    info['reason'] = reason
            if info['id'] == 'perekrestok':
                info['reason'] = 'Прямой розничный каталог; отдельный канал опубликованных акций Едадила для десяти адресных каталогов в радиусе 3 км от дома. Полный ассортимент и физические остатки не подтверждены. Яндекс Еда исключена.'
        self.results = {}
        self.last_status = {}
        self.coverage_journal = CoverageJournal(runtime)
        self.price_history = PriceHistory(runtime)
        from .catalog_queue import CatalogQueue
        self.catalog_queue=CatalogQueue(runtime)
        from .shopping import ShoppingState
        self.shopping = ShoppingState(runtime)
        self.locks = {}
        from .priority_lock import PriorityLock
        self.search_lock = PriorityLock()
        self.browser_search_lock = asyncio.Lock()
        self.search_snapshots: dict[str, SearchSnapshot] = {}
        self.snapshot_ttl_seconds = 300
        self.snapshot_capacity = 20
        self.snapshot_clock = time.monotonic

    @staticmethod
    def annotate_freshness(result: SourceResult, *, cached: bool) -> SourceResult:
        result.cache_hit = cached
        ages = []
        for offer in result.offers:
            offer.cache_hit = cached
            try:
                timestamp = datetime.fromisoformat(offer.observed_at.replace("Z", "+00:00"))
                if timestamp.tzinfo is not None:
                    ages.append(max(0.0, (datetime.now(timezone.utc) - timestamp).total_seconds()))
            except ValueError:
                pass
        result.data_age_seconds = round(max(ages), 3) if ages else None
        return result

    def sources(self):
        from .preferences import sales_scope_allowed, source_policy
        history = self.coverage_journal.data['networks']
        result = []
        for info in self.catalog:
            source = info['id']
            check = history.get(source)
            if check and (info.get('excluded_by_user') or not sales_scope_allowed(source, check.get('sales_channel'))):
                check = None
            result.append({**source_entry(info, self.last_status.get(source), provider_present=source in self.providers),
                           'policy':source_policy(source, info), 'historical_check':check,
                           'history_is_current_verification':False})
        return result

    def _check_summary(self, result, request):
        info = next((item for item in self.catalog if item["id"] == result.source), {})
        allowed_offers = [offer for offer in result.offers if offer.sales_channel not in EXCLUDED_SALES_CHANNELS]
        summary = result.model_dump(exclude={"offers"}) | {"offer_count": len(allowed_offers), "checked_at": now(),
                   "checked_query": request.query, "checked_address": request.location.address,
                   "checked_radius_m": request.location.radius_m}
        summary.update({field: None for field in COUNT_FIELDS})
        summary['assortment_complete'] = False
        summary['catalog_scope'] = 'partial_query' if result.truncated or result.status == 'partial' else 'query_results'
        capable = (catalog_capable(info, result.source in self.providers, result.read_method)
                   and result.status in SUCCESS_STATUSES and result.read_method != 'access_check')
        declared_scope = result.browser_evidence.get('scope')
        if capable and declared_scope in {'published_promotions', 'published_district_promotions'}:
            summary['catalog_scope'] = declared_scope
        scoped = [offer.model_copy(deep=True) for offer in allowed_offers if offer.source == result.source] if capable else []
        ranked = rank(scoped, request) if capable else None
        priced = set(ranked['accepted_branch_ids']) if ranked else set()
        states = {str(b['store_id']):b for b in result.browser_evidence.get('branches', [])
                  if isinstance(b, dict) and b.get('store_id')}
        stores = {s.id:s.model_dump() for s in result.stores}
        for offer in scoped:
            if offer.store:
                stores.setdefault(offer.store.id, offer.store.model_dump())
        for code, item in states.items():
            stores.setdefault(code, {'id':code, 'address':item.get('address'), 'name':info.get('name')})
        stamps = {}
        for offer in scoped:
            if offer.store and offer.store.id in priced:
                stamps[offer.store.id] = max(stamps.get(offer.store.id, ''), offer.observed_at)
        summary['branch_checks'] = []
        for code, store in stores.items():
            if store.get('distance_m') is not None and store['distance_m'] > request.location.radius_m:
                continue
            if request.pyaterochka_store not in (None, 'nearby', code):
                continue
            item = states.get(code, {})
            state = 'prices_observed' if code in priced else item.get('state')
            if state == 'offers':
                state = 'filtered'
            if not state:
                state = 'not_confirmed' if capable else 'catalog_failed'
            summary['branch_checks'].append({'store':store, 'state':state, 'query':request.query,
                'observed_at':stamps.get(code) or item.get('observed_at') or result.observed_at,
                'full_assortment_verified':False})
        if ranked:
            counts = ranked['group_counts']
            summary.update({"matched_offer_count": ranked["matched_offers"],
                            "nearby_catalog_offer_count": counts["nearby_catalog"],
                            "address_catalog_offer_count": counts["address_catalog"],
                            "confirmed_nearby_offer_count": counts["nearby_confirmed"],
                            "confirmed_delivery_offer_count": counts["delivery_confirmed"],
                            "candidate_offer_count": sum(counts[key] for key in ("nearby_unconfirmed", "delivery_unconfirmed", "catalog_only")),
                            "catalog_only_offer_count": counts["catalog_only"]})
        return summary

    def _apply_product_labels(self, result):
        from .catalog_labels import apply_product_labels, supports_product_fields
        if result.status not in SUCCESS_STATUSES or result.read_method == 'access_check':
            return result
        positions = [index for index, offer in enumerate(result.offers)
                     if offer.source == result.source and supports_product_fields(offer.source, offer.sales_channel)]
        if positions:
            try:
                # Read once for the batch; a damaged local label must not discard live prices.
                offers = [result.offers[index].model_copy(deep=True) for index in positions]
                enriched = apply_product_labels(self.transport.runtime, offers)
                if len(enriched) != len(positions):
                    raise ValueError('label_batch_size_changed')
            except (OSError, ValueError, sqlite3.Error):
                return result
            for index, offer in zip(positions, enriched, strict=True):
                result.offers[index] = offer
        return result

    async def run_source(self, source, req):
        from .budget import current_budget,BudgetExceeded
        budget=current_budget.get()
        if budget and budget.exhausted:
            return SourceResult(source=source,status='partial',read_method='access_check',error_code='request_budget',message='Лимит запросов исчерпан; источник не прочитан.')
        info = next((item for item in self.catalog if item["id"] == source), {})
        if info.get("excluded_by_user"):
            return SourceResult(source=source, status="disabled", message=info["reason"])
        started = time.monotonic()
        loyalty = req.allow_loyalty if source == "globus" else None
        exact_dixy = source == "dixy" and req.dixy_store_id is not None
        exact_kb = source == "krasnoe_beloe" and req.kb_store_id is not None
        exact_winelab = source == "winelab" and req.winelab_store_id is not None
        key = (source, req.query.lower().strip(), req.location.model_dump_json(), req.per_source_limit,
               req.pyaterochka_store, tuple(req.exclude), loyalty)
        if exact_dixy:
            key += (req.dixy_store_id,)
        if exact_kb:
            key += (req.kb_store_id,)
        if exact_winelab:
            key += (req.winelab_store_id,)
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            hit = self.results.get(key)
            if not req.refresh and hit and time.monotonic() - hit[0] < 600:
                result = self._apply_product_labels(hit[1].model_copy(deep=True))
                self.annotate_freshness(result, cached=True)
                self.last_status[source] = self._check_summary(result, req)
                return result
            try:
                info = next((item for item in self.catalog if item["id"] == source), {})
                if exact_dixy or exact_kb or exact_winelab or (source == "pyaterochka" and req.pyaterochka_store):
                    result = await self._fetch_source(source, req)
                elif source in self.pomerado.configured:
                    async with self.browser_search_lock:
                        result = await self.pomerado.search(source, req, self.catalog)
                elif info.get("agent_browser_primary"):
                    result = SourceResult(source=source, status="partial", read_method="access_check",
                        message=info.get("reason") or "Фоновое подключение этого магазина ещё не настроено. Поиск не управляет компьютером и не открывает окна.")
                elif source not in self.providers:
                    result = SourceResult(source=source, status="disabled", message=info.get("reason") or "Каталог пока не подключён.")
                else:
                    result = await self._fetch_source(source, req)
            except BudgetExceeded:
                result=SourceResult(source=source,status='partial',read_method='access_check',error_code='request_budget',message='Исчерпан лимит запросов каталога.')
            except NeedsLogin as e:
                result = SourceResult(source=source, status="needs_login", error_code=failure(e)[0], message=failure(e)[1])
            except NetworkBlocked as e:
                result = SourceResult(source=source, status="network_blocked", error_code=failure(e)[0], message=failure(e)[1])
            except httpx.HTTPStatusError as e:
                result = access_failure(source, info.get("name", source), e.response)
                if result is None:
                    result = SourceResult(source=source, status="error", message="Ответ магазина не удалось обработать.")
                result.error_code = failure(e)[0]
            except httpx.RequestError as e:
                result = SourceResult(source=source, status="error", read_method="access_check",
                    error_code=failure(e)[0], message=failure(e)[1])
            except asyncio.TimeoutError:
                result = SourceResult(source=source, status="error", error_code='timeout', message="Магазин не ответил за отведённое время.")
            except Exception as e:
                result = SourceResult(source=source, status="error", error_code='invalid_data', message='Не удалось разобрать ответ магазина.')
            result.elapsed_ms = round((time.monotonic() - started) * 1000)
            self.annotate_freshness(result, cached=False)
            if result.status in SUCCESS_STATUSES:
                self.results[key] = (time.monotonic(), result.model_copy(deep=True))
            self._apply_product_labels(result)
            self.last_status[source] = self._check_summary(result, req)
            try:
                self.coverage_journal.record(req,result)
                self.price_history.record(req,result)
            except (OSError, sqlite3.Error):
                pass  # A local audit-write failure must not discard live prices.
            return result

    async def _fetch_source(self, source, req):
        provider = self.providers[source]
        if source == "dixy" and req.dixy_store_id is not None and isinstance(provider, MultiCatalog):
            provider = provider.direct
        if source not in BROWSER_SEARCH_SOURCES or getattr(provider, "background_http", False):
            return await asyncio.wait_for(provider.search(req), timeout=100)
        # Waiting for another browser does not consume this store's read timeout.
        async with self.browser_search_lock:
            try:
                return await asyncio.wait_for(provider.search(req), timeout=100)
            finally:
                await self.transport.release_source_browser(source)

    def _requested_sources(self, request):
        registry = {info["id"]: info for info in self.catalog}
        if request.pyaterochka_store:
            return ["pyaterochka"], ["pyaterochka"]
        requested = list(dict.fromkeys(request.sources or [item["id"] for item in self.catalog
            if not closed(item) and not redirected(item) and not item.get("excluded_by_user")]))
        unknown = [source for source in requested if source not in registry]
        if unknown:
            raise ValueError("Неизвестные источники: " + ", ".join(unknown))
        resolved = []
        for source in requested:
            visited = set()
            while source in registry and source not in visited:
                visited.add(source)
                info = registry[source]
                if closed(info):
                    break
                alias = info.get("alias_of")
                if alias:
                    source = alias
                    continue
                if not redirected(info) and source not in resolved:
                    resolved.append(source)
                break
        return requested, resolved

    def _prune_snapshots(self):
        for search_id, snapshot in list(self.search_snapshots.items()):
            if self.snapshot_clock() - snapshot.created >= self.snapshot_ttl_seconds:
                self.search_snapshots.pop(search_id, None)

    def _save_snapshot(self, request, results, *, recomputed_from=None):
        parent = self._get_snapshot(recomputed_from) if recomputed_from else None
        self._prune_snapshots()
        while len(self.search_snapshots) >= self.snapshot_capacity:
            self.search_snapshots.pop(next(iter(self.search_snapshots)))
        stamp=time.time()
        for result in results:
            for state in result.browser_evidence.get('pagination',[]):
                state.setdefault('read_at',stamp)
        search_id = uuid.uuid4().hex
        self.search_snapshots[search_id] = SearchSnapshot(request=request.model_copy(deep=True),
            results=[result.model_copy(deep=True) for result in results],
            created=parent.created if parent else self.snapshot_clock(),
            created_at=parent.created_at if parent else now(), recomputed_from=recomputed_from)
        for result in results:
            if result.cache_hit:
                continue
            for state in result.browser_evidence.get('pagination',[]):
                if state.get('source') and state.get('query'):
                    self.catalog_queue.record(request,state,catalog_result=result)
        return search_id

    def _get_snapshot(self, search_id):
        self._prune_snapshots()
        snapshot = self.search_snapshots.get(search_id)
        if snapshot is None:
            raise ValueError("Поиск не найден или старше пяти минут. Выполните новый поиск.")
        from .field_feedback import FieldFeedback
        FieldFeedback(self.transport.runtime).decorate([o for r in snapshot.results for o in r.offers])
        return snapshot

    def get_search_request(self, search_id: str) -> SearchRequest:
        return self._get_snapshot(search_id).request.model_copy(deep=True)

    def get_search_catalog_prices(self, search_id: str):
        """Export observed prices before display limits, including non-sale items.

        These are raw catalog observations, not recommendations. Consumers must
        check store, channel, availability and quantity conditions. This read
        neither fetches retailers nor changes the snapshot's original expiry.
        """
        snapshot = self._get_snapshot(search_id)
        from .field_feedback import FieldFeedback
        offers = [offer for result in snapshot.results if result.source not in EXCLUDED_SOURCES
                  for offer in (result.offers + result.catalog_price_evidence
                                if result.source in {'globus','pyaterochka'} else result.offers)
                  if offer.sales_channel not in EXCLUDED_SALES_CHANNELS]
        FieldFeedback(self.transport.runtime).decorate(offers)
        return {"search_id": search_id, "request": snapshot.request.model_dump(),
                "snapshot_created_at": snapshot.created_at,
                "scope": "raw_observed_catalog_prices_not_recommendations",
                "offers": [offer.model_dump() for offer in offers]}

    def get_search_result(self, search_id: str):
        snapshot = self._get_snapshot(search_id)
        return self._comparison(snapshot.request, snapshot.results, search_id,
                                supplemented=any(row.read_method == "agent_browser" for row in snapshot.results))

    def recompare(self, search_id: str, changes: RecompareRequest):
        snapshot = self._get_snapshot(search_id)
        request = SearchRequest.model_validate({**snapshot.request.model_dump(),
            **changes.model_dump(exclude_none=True), "refresh": False})
        # Retain the raw catalog and its original expiry; repeated reranking must
        # never turn an old observation into a new retailer check.
        derived_id = self._save_snapshot(request, snapshot.results, recomputed_from=search_id)
        return self.get_search_result(derived_id)

    def latest_search_result(self):
        self._prune_snapshots()
        if not self.search_snapshots:
            raise ValueError("Свежих результатов пока нет. Выполните поиск.")
        return self.get_search_result(next(reversed(self.search_snapshots)))

    async def replace_browser_source(self, search_id: str, result: SourceResult):
        """Merge an already validated observation; never fetch a retailer here.

        There is no await between lookup and replacement, so a poll/search cannot
        interleave a partial snapshot update. The caller validates browser data.
        """
        snapshot = self._get_snapshot(search_id)
        if any(info["id"] == result.source and info.get("excluded_by_user") for info in self.catalog):
            raise ValueError("Этот магазин исключён пользователем из поиска и сравнений.")
        if result.read_method != "agent_browser":
            raise ValueError("Нужно проверенное наблюдение из браузера.")
        position = next((i for i, item in enumerate(snapshot.results) if item.source == result.source), None)
        if position is None:
            raise ValueError("Этот магазин не участвовал в исходном поиске.")
        snapshot.results[position] = self.annotate_freshness(result.model_copy(deep=True), cached=False)
        self.last_status[result.source] = self._check_summary(snapshot.results[position], snapshot.request)
        return self._comparison(snapshot.request, snapshot.results, search_id, supplemented=True)

    async def search(self, req: SearchRequest):
        async with self.search_lock:
            self.transport.cache.clear()
            return await self._search(req)

    async def _search(self, req: SearchRequest):
        _, requested = self._requested_sources(req)
        enabled = [source for source in requested if source in self.providers]
        progress = current_progress.get()
        completed = []
        if progress is not None:
            progress.update(phase='reading', pending=list(enabled), completed=[])
        from .budget import current_budget
        parent = current_budget.get()
        reservations = dict(zip(enabled, parent.reserve(len(enabled)))) if parent and len(enabled) > 1 else {}
        async def read(source):
            share = reservations.get(source)
            token = current_budget.set(share) if share is not None else None
            try:
                result = await self.run_source(source, req)
            finally:
                if share is not None:
                    share.release()
                    current_budget.reset(token)
            completed.append(result)
            if progress is not None:
                progress['pending'] = [s for s in enabled if s not in {r.source for r in completed}]
                progress['completed'] = [{'source': r.source, 'status': r.status, 'offer_count': len(r.offers),
                                          'error_code': r.error_code} for r in completed]
                partial_req = req.model_copy(update={'limit': min(5, req.limit)})
                offers = [o.model_copy(deep=True) for r in completed if r.status in SUCCESS_STATUSES
                          and r.read_method != 'access_check' and r.source not in EXCLUDED_SOURCES
                          for o in r.offers if o.source == r.source and o.sales_channel not in EXCLUDED_SALES_CHANNELS]
                tastes=self.shopping.read('tastes')
                offers=[o for o in offers if (self.shopping.preference(o,req.purpose,tastes) or {}).get('verdict')!='avoid']
                partial = rank(offers, partial_req)
                progress['partial'] = {key: partial[key] for key in ('groups', 'matched_offers', 'recommendation_status')}
            return result
        stopped=None
        try:
            results = await asyncio.gather(*(read(source) for source in enabled))
        except asyncio.CancelledError:
            stopped='user_cancelled' if progress and progress.get('cancel_requested') else 'time_limit'
            results=list(completed)
            for source in enabled:
                if source not in {r.source for r in results}:
                    results.append(SourceResult(source=source,status='partial',read_method='access_check',error_code=stopped,
                        message='Поиск остановлен до завершения этого источника.'))
        for source in requested:
            if source not in self.providers:
                info = next(item for item in self.catalog if item["id"] == source)
                results.append(SourceResult(source=source, status="disabled", message=info.get("reason", "Каталог не подключён")))
        search_id = self._save_snapshot(req, results)
        response=self._comparison(req, results, search_id)
        if stopped:response.update(stop_reason=stopped,partial=True)
        return response

    def _comparison(self, req, results, search_id, *, supplemented=False):
        # Serving a later supplement updates only derived age, never the original
        # observation timestamp or the raw snapshot used for subsequent merges.
        snapshot = self._get_snapshot(search_id)
        reused = snapshot.recomputed_from is not None
        results = [self.annotate_freshness(result.model_copy(deep=True), cached=reused or result.cache_hit) for result in results]
        registry = {info["id"]: info for info in self.catalog}
        requested, resolved = self._requested_sources(req)
        current = {result.source: result for result in results}
        offers = [offer.model_copy(deep=True) for result in results
                  if catalog_capable(registry.get(result.source, {}), result.source in self.providers, result.read_method)
                  and result.status in SUCCESS_STATUSES and result.read_method != "access_check"
                  for offer in result.offers if offer.source == result.source and offer.sales_channel not in EXCLUDED_SALES_CHANNELS]
        if any(offer.source == "dixy" for offer in offers):
            # Continuations and saved searches can predate the local field audit.
            from .dixy_field_store import DixyProductFields
            offers = DixyProductFields(self.transport.runtime).apply_offers(offers)
        if any(offer.source == "perekrestok" and offer.sales_channel == "direct" for offer in offers):
            from .perekrestok_photos import PerekrestokPhotos
            offers = PerekrestokPhotos(self.transport.runtime).apply_offers(offers)
        if any(offer.source == "globus" and offer.sales_channel == "direct" for offer in offers):
            from .catalog_labels import apply_globus_image_fields
            offers = apply_globus_image_fields(self.transport.runtime, offers)
        if any(offer.source == "magnit" and offer.sales_channel == "magnit_in_store" for offer in offers):
            from .catalog_labels import apply_magnit_package_fields
            offers = apply_magnit_package_fields(self.transport.runtime, offers)
        if any(offer.source == "lenta" for offer in offers):
            from .catalog_labels import apply_lenta_fields
            offers = apply_lenta_fields(self.transport.runtime,offers)
        from .field_feedback import FieldFeedback
        FieldFeedback(self.transport.runtime).decorate(offers)
        ranked = rank(offers, req)
        ranked['shopper_reports']=[{'source':o.source,'id':o.id,'name':o.name,'store':o.store.model_dump() if o.store else None,
            'report':o.metrics['field_feedback']} for o in offers if (o.metrics.get('field_feedback') or {}).get('blocks_recommendation')]
        tastes=self.shopping.read('tastes')
        if tastes:
            from .shopping import reference_key
            from .market import price_row
            avoided=[];liked=[];remaining=[]
            for offer in offers:
                pref=self.shopping.preference(offer,req.purpose,tastes)
                if pref and pref['verdict']=='avoid':avoided.append({'offer':price_row(offer),'preference':pref})
                else:
                    remaining.append(offer.model_copy(deep=True))
                    if pref:liked.append({'offer':price_row(offer),'preference':pref})
            if avoided:
                filtered=rank(remaining,req)
                for key in ('winners','groups','preferred_group','recommendation_status','deals','deal_categories',
                            'discount_offers','discount_offers_by_source','conditional_discount_offers','substitutions',
                            'distinct_discount_count','conditional_discount_count','group_distinct_counts'):
                    if key in filtered:ranked[key]=filtered[key]
            ranked['recommendable_after_preferences']=len(remaining)
            ranked['personal_exclusions']=avoided
            ranked['liked_products']=liked
        if req.match_queries:
            attempts = [a for r in results for a in r.browser_evidence.get('category_attempts', [])]
            ranked.update(category_queries=req.match_queries, category_attempts=attempts,
                searched_sources=[r.source for r in results], full_market=False,
                tasks_not_completed=max(0,len(req.match_queries)*len(resolved)-len(attempts))
                    + sum(a.get('limited') or a.get('error_code')=='batch_budget' for a in attempts),
                collection_stopped_by_budget=any(r.browser_evidence.get('collection_stopped_by_budget') for r in results))
        try:
            self.price_history.decorate(ranked)
        except sqlite3.Error:
            ranked['price_history_status'] = 'temporarily_unavailable'
        pyat = current.get("pyaterochka")
        branch_rows = []
        if pyat:
            prices = ranked.pop("pyaterochka_branch_prices", {})
            for item in pyat.browser_evidence.get("branches", []):
                code = item["store_id"]
                stats = prices.pop(code, {"matched": 0, "best": {}})
                state = "offers" if stats["matched"] else item["state"]
                if state == "offers" and not stats["matched"]:
                    state = "filtered"
                branch_rows.append({**item, **stats, "state": state})
            for code, stats in prices.items():
                store = next(o.store for o in offers if o.store and o.store.id == code and o.source == "pyaterochka")
                branch_rows.append({"store_id": code, "address": store.address, "distance_m": store.distance_m,
                                    "state": "offers", **stats})
        ranked.pop("pyaterochka_branch_prices", None)
        ranked["pyaterochka_branches"] = sorted(branch_rows, key=lambda row: row["distance_m"])
        order = list(current) + [source for source in registry if source not in current]
        sources = []
        for source in order:
            result = current.get(source)
            check = self._check_summary(result, req) if result and result.status != "disabled" and not registry[source].get("excluded_by_user") else None
            entry = source_entry(registry[source], check, provider_present=source in self.providers,
                                 checked_in_search=bool(check), requested=source in requested or source in resolved)
            if result and result.status == "disabled":
                entry["status"] = "disabled"
                entry["message"] = result.message
            elif not result and not closed(registry[source]) and not redirected(registry[source]) and not registry[source].get("excluded_by_user"):
                entry["message"] = "В этом поиске не проверялся. " + registry[source].get("reason", "")
            sources.append(entry)
        summary = {"listed_network_count": len(sources),
                   "catalog_nearby_source_count": sum(bool(item["nearby_catalog_offer_count"]) for item in sources),
                   "catalog_address_source_count": sum(bool(item["address_catalog_offer_count"]) for item in sources),
                   "independent_catalog_source_count": sum(item["independent_catalog_source"] for item in sources),
                   "checked_source_count": sum(item["checked_in_search"] for item in sources),
                   "confirmed_nearby_source_count": sum(bool(item["confirmed_nearby_offer_count"]) for item in sources),
                   "confirmed_delivery_source_count": sum(bool(item["confirmed_delivery_offer_count"]) for item in sources),
                   "catalog_candidate_source_count": sum(bool(item["candidate_offer_count"]) for item in sources),
                   "blocked_source_count": sum(item["readiness"] == "network_blocked" for item in sources),
                   "unavailable_source_count": sum(item["readiness"] in FAILURE_LABELS for item in sources),
                   "closed_network_count": sum(item["readiness"] == "closed" for item in sources),
                   "redirected_network_count": sum(item["readiness"] == "redirected" for item in sources),
                   "excluded_by_user_count": sum(bool(item.get("excluded_by_user")) for item in sources),
                   "catalog_not_connected_count": sum(not item["independent_catalog_source"] and item["readiness"] not in ("closed", "redirected", "excluded_by_user") for item in sources)}
        snapshot = self._get_snapshot(search_id)
        expires_in = max(0, int(self.snapshot_ttl_seconds - (self.snapshot_clock() - snapshot.created)))
        browser_tasks = []  # Desktop/focus-changing tasks remain disabled.
        background_web_tasks = []  # Current user scope forbids manual browser supplements.


        branches = []
        if req.pyaterochka_store in (None, 'nearby'):
            selected_sources = [row for row in sources if row['requested'] and not row.get('excluded_by_user')
                                and row['readiness'] not in {'closed', 'redirected'}]
            try:
                if selected_sources:
                    branches = list(nearby_audit_branches(selected_sources, self.coverage_journal.data, req.location))
            except (OSError, ValueError, KeyError, TypeError):
                # A damaged optional directory must not lose valid search results.
                pass

        def serialize(value):
            if hasattr(value, "model_dump"):
                return value.model_dump()
            if isinstance(value, dict):
                return {key: serialize(item) for key, item in value.items()}
            if isinstance(value, list):
                return [serialize(item) for item in value]
            return value
        return serialize({"search_id": search_id, "query": req.query, "mode": req.mode, "location": req.location, "generated_at": now(),
                          "quantity": req.quantity, "allow_loyalty": req.allow_loyalty,
                          "verified_only": req.verified_only, "catalog_only": req.catalog_only, "pyaterochka_store": req.pyaterochka_store, "execution_mode": "background", "interactive_browser_enabled": False,
                          "freshness": {"requested": "recomparison" if reused else ("live" if req.refresh else "cache_allowed"),
                                        "recalculated_without_fetch": reused,
                                        "recomputed_from_search_id": snapshot.recomputed_from,
                                        "cache_ttl_seconds": 600 if not req.refresh and not reused else 0,
                                        "cached_sources": [result.source for result in results if result.cache_hit],
                                        "snapshot_created_at": snapshot.created_at,
                                        "snapshot_expires_in_seconds": expires_in,
                                        "browser_supplement_applied": supplemented,
                                        "note": ("Пересчитано по уже полученному каталогу; цены заново не запрашивались. " if reused else "") + "Время observed_at — время получения данных магазина. generated_at — время формирования ответа. Наличие может измениться после проверки."},
                          "comparison_scope": "Лучшие среди найденных предложений с прочитанным каталогом. Список сетей включает недоступные, неподключённые и закрытые сервисы; они не считаются проверенными источниками цен. Это не полный рынок.",
                          "distance_note": "Расстояние по прямой, не пеший маршрут.",
                          "delivery_note": "Сравниваются цены выбранного каталога. Оформление, тариф и сроки доставки не проверяются." if req.catalog_only else "Неизвестные стоимость и минимум доставки не считаются нулём. Общая сумма заказа выводится только при известных условиях.",
                          "nutrition_note": "Меньше калорий, больше белка и клетчатки. Неизвестные значения не заменяются нулями; оценка — нижняя граница при неполной маркировке.",
                          **ranked, "sources": sources, "coverage_summary": summary, "comparison_gaps": comparison_gaps(sources, branches), "browser_tasks": browser_tasks, "background_web_tasks": background_web_tasks,
                          "not_connected": [info for info in sources if not info["independent_catalog_source"] and not closed(info) and not redirected(info) and not info.get("excluded_by_user")]})
