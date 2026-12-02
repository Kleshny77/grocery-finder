"""Evidence validation shared by background artifacts and historical imports."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .models import Nutrition, Offer, SourceResult
from .normalize import clean, finalize_offer
from .ranking import normalized_address, relevance
from .transport import SITES


class BrowserNutrition(Nutrition):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class BrowserProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str = Field(min_length=1, max_length=150)
    name: str = Field(min_length=2, max_length=500)
    url: str
    price_rub: float = Field(gt=0)
    amount: float | None = Field(default=None, gt=0)
    amount_unit: Literal["g", "ml", "piece", "unknown"] = "unknown"
    price_basis: Literal["package", "kg", "liter", "piece"] = "package"
    available: StrictBool | None = None
    availability_evidence: str = Field(min_length=3, max_length=400)
    requires_loyalty: StrictBool = False
    nutrition: BrowserNutrition = Field(default_factory=BrowserNutrition)
    notes: list[str] = Field(default_factory=list, max_length=10)


class BrowserObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=80)
    query: str = Field(min_length=2, max_length=150)
    selected_address: str = Field(min_length=5, max_length=250)
    page_url: str
    captured_at: datetime
    fulfillment_evidence: str = Field(min_length=3, max_length=400)
    screenshot_path: str | None = None
    stock_visibility_verified: StrictBool = False
    stock_visibility_evidence: str | None = Field(default=None, max_length=400)
    products: list[BrowserProduct] = Field(default_factory=list, max_length=100)
    no_matches_evidence: str | None = Field(default=None, min_length=3, max_length=400)


HOSTS = {
    "vkusvill": {"vkusvill.ru", "www.vkusvill.ru"},
    "ozon_fresh": {"ozon.ru", "www.ozon.ru"},
    "perekrestok": {"perekrestok.ru", "www.perekrestok.ru"},
    "pyaterochka": {"5ka.ru", "www.5ka.ru"},
    "chizhik": {"chizhik.club", "www.chizhik.club"},
    "samokat": {"samokat.ru", "web.samokat.ru"},
    "kuper": {"kuper.ru", "web.kuper.ru"},
    "spar": {"myspar.ru", "www.myspar.ru"},
}
for _source, _url in SITES.items():
    _host = urlparse(_url).hostname
    if _host:
        HOSTS.setdefault(_source, set()).add(_host)


def safe_url(value: str, source: str) -> str:
    try:
        parsed = urlparse(value)
        permitted = parsed.scheme == "https" and parsed.hostname in HOSTS.get(source, set()) and not parsed.username and not parsed.password and parsed.port in (None, 443)
    except ValueError:
        permitted = False
    if not permitted:
        raise ValueError("Нужна ссылка на официальный сайт выбранного магазина.")
    # The visible URL can contain attribution/session identifiers. Product and
    # search evidence needs only public routing parameters, never those values.
    allowed = {"text", "q", "miniapp", "page", "category_was_predicted", "deny_category_prediction"}
    if source == "bristol":
        allowed.add("s")  # Public search text on the official storefront.
    pairs = []
    for key, val in parse_qsl(parsed.query):
        if key not in allowed or (key == "miniapp" and val != "supermarket"):
            continue
        if key == "page" and not val.isdigit():
            continue
        if key in {"category_was_predicted", "deny_category_prediction"} and val not in {"true", "false"}:
            continue
        pairs.append((key, val))
    query = urlencode(pairs)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", query, ""))


def validate_observation(observation: BrowserObservation, req, registry: list[dict], *, workspace: Path,
                         current_time: datetime | None = None) -> SourceResult:
    info = next((x for x in registry if x["id"] == observation.source), {})
    if not info.get("browser_assist") or not info.get("catalog_implemented") or info.get("service_closed") or info.get("alias_of") or info.get("access_mode") in {"access_guard", "closed", "redirect"}:
        raise ValueError("Для этого магазина фоновый каталог ещё не подтверждён.")
    if not observation.products and not clean(observation.no_matches_evidence):
        raise ValueError("Для пустой выборки нужно видимое подтверждение, что подходящих товаров в просмотренной выдаче нет.")
    if req.sources and observation.source not in req.sources:
        raise ValueError("Этот магазин не входит в выбранные источники поиска.")
    if clean(observation.query).casefold() != clean(req.query).casefold():
        raise ValueError("Наблюдение относится к другому поисковому запросу.")
    if normalized_address(observation.selected_address) != normalized_address(req.location.address):
        raise ValueError("Выбранный сайтом адрес не совпадает с адресом поиска.")
    captured = observation.captured_at
    if captured.tzinfo is None:
        raise ValueError("Время наблюдения должно содержать часовой пояс.")
    current_time = current_time or datetime.now(timezone.utc)
    age = (current_time - captured).total_seconds()
    if age < -30 or age > 300:
        raise ValueError("Наблюдение устарело или имеет неверное время. Нужен новый живой просмотр.")
    page_url = safe_url(observation.page_url, observation.source)
    if observation.source == "ozon_fresh":
        page = urlparse(page_url)
        fresh_route = page.path.startswith("/category/supermarket") or page.path.startswith(("/search/", "/product/"))
        if parse_qs(page.query).get("miniapp") != ["supermarket"] or not fresh_route:
            raise ValueError("Для Ozon требуется страница Fresh, а не общий маркетплейс.")
    fulfillment_text = clean(observation.fulfillment_evidence)
    if re.search(r"пункт\s+(?:выдачи|ozon|озон)|\bпвз\b|самовывоз", fulfillment_text, re.I):
        raise ValueError("Нужно подтверждение доставки домой, а не адрес пункта выдачи или самовывоза.")
    if not re.search(r"достав|привез|курьер|до\s+двер|домой|на\s+дом", fulfillment_text, re.I):
        raise ValueError("Нужно видимое подтверждение доставки по выбранному адресу.")
    evidence = {"page_url": page_url, "selected_address": clean(observation.selected_address),
                "captured_at": captured.astimezone(timezone.utc).isoformat(),
                "fulfillment_evidence": clean(observation.fulfillment_evidence)}
    if observation.no_matches_evidence:
        evidence["no_matches_evidence"] = clean(observation.no_matches_evidence)
    if observation.screenshot_path:
        path = Path(observation.screenshot_path).resolve()
        roots = [workspace.resolve() / "work", workspace.resolve() / "outputs"]
        if not any(path.is_relative_to(root) for root in roots) or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"} or not path.is_file():
            raise ValueError("Снимок должен быть изображением из рабочей папки задачи.")
        evidence["screenshot_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    if info.get("browser_stock_requires_login"):
        if observation.stock_visibility_verified and not clean(observation.stock_visibility_evidence):
            raise ValueError("Нужно видимое подтверждение доступа к актуальным остаткам после входа, без аккаунтных данных.")
        if any(row.available is True for row in observation.products) and not observation.stock_visibility_verified:
            raise ValueError("Магазин скрывает актуальные остатки до входа. Одна кнопка корзины не подтверждает наличие; используйте available=null.")
        evidence["stock_visibility_verified"] = observation.stock_visibility_verified
        if observation.stock_visibility_evidence:
            evidence["stock_visibility_evidence"] = clean(observation.stock_visibility_evidence)
    ids, offers = set(), []
    for row in observation.products:
        if any(len(note) > 400 for note in row.notes):
            raise ValueError("Примечание к товару слишком длинное.")
        if row.id in ids:
            raise ValueError("В наблюдении повторяется идентификатор товара.")
        ids.add(row.id)
        url = safe_url(row.url, observation.source)
        if observation.source == "ozon_fresh" and not urlparse(url).path.startswith("/product/"):
            raise ValueError("Нужна карточка товара именно Ozon Fresh.")
        if row.available is True and re.search(r"нет\s+в\s+наличии|недоступен|недоступна|распродан|товар\s+закончился", clean(row.availability_evidence), re.I):
            raise ValueError("Подтверждение доступности противоречит отметке наличия.")
        offer = finalize_offer(Offer(id=row.id, source=observation.source, name=clean(row.name), url=url,
            price_rub=row.price_rub, amount=row.amount, amount_unit=row.amount_unit, price_basis=row.price_basis,
            requires_loyalty=row.requires_loyalty, nutrition=row.nutrition,
            fulfillment="delivery", availability="confirmed" if row.available is True else "unavailable" if row.available is False else "unknown",
            delivery_address_verified=True, delivery_verified_address=clean(observation.selected_address),
            observed_at=evidence["captured_at"], evidence_urls=[page_url, url],
            warnings=["Живое чтение агентом из браузера; выборка ограничена просмотренными товарами.",
                      "Доставка и сборы для этой покупки не рассчитаны; точное количество на складе неизвестно.",
                      "Подтверждение доступности на сайте: " + clean(row.availability_evidence), *[clean(note) for note in row.notes]]))
        if relevance(offer, req):
            offers.append(offer)
    return SourceResult(source=observation.source, status="partial", offers=offers, truncated=True,
                        observed_at=evidence["captured_at"], read_method="agent_browser", browser_evidence=evidence,
                        message="Каталог прочитан агентом в обычном браузере для проверенного адреса. Выборка неполная; условия оплаты доставки проверяются отдельно.")
