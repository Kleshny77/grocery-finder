"""Physical branch promotions and a separate closed online storefront."""
from __future__ import annotations

import re

from .models import SourceResult
from .normalize import clean
from .transport import NetworkBlocked
from .retail_promotions import BranchPromotions

RETAILER = '96215aea-1d92-40de-872e-4ac1e0c08f3b'
SHOP = '771ac61b-7bd3-4711-b929-10eb8563b843'
ADDRESS = 'Москва, Амурская улица, 2Ак2'


class YarcheRetail(BranchPromotions):
    id, name = 'yarche', 'Ярче!'
    background_http = True

    def __init__(self, transport):
        super().__init__(transport)
        from .yarche_native import YarcheNative
        self.native=YarcheNative(transport)

    async def search(self, req):
        native=await self.native.search(req) if getattr(self,'native',None) else None
        if native and native.status in {'ok','partial','unsupported_region'}:
            return native
        result = await super().search(req)
        if result.status == 'unsupported_region':
            return result
        if native:result.browser_evidence.update(native_status=native.status,native_message=native.message)
        result.message += (' Филиал и фильтр каталога проверяются при каждом чтении. '
            'КБЖУ и время последнего изменения цен неизвестны. '
            + ('Прямой каталог сейчас недоступен; использован отдельный канал Едадила. ' if native else '')
            + ('Совпадений в акциях нет; это не означает, что товара нет в магазине.' if not result.offers else ''))
        return result

SITE = "https://yarcheplus.ru/"


def closure_notice(html: str) -> bool:
    text = clean(re.sub(r"<style[\s\S]*?</style>", "", html, flags=re.I)).lower()
    return "с 1 ноября 2026" in text and "интернет-магазин" in text and bool(re.search(r"прекратил\s+работу|прекращает\s+работу", text))


class Yarche:
    id, name = "yarche_online", "Ярче! — интернет-магазин"

    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        response = await self.t.http.get(SITE)
        # The site deliberately serves its closure announcement with HTTP527.
        if closure_notice(response.text):
            return SourceResult(source=self.id, status="disabled", offers=[],
                message="Официальный интернет-магазин Ярче! прекратил работу с 1 ноября 2026. Розничные магазины продолжают работать, но текущий онлайн-каталог и остатки недоступны. Источник: https://yarcheplus.ru/.")
        response.raise_for_status()
        raise NetworkBlocked("Ярче! изменил страницу сервиса; актуальный каталог по домашнему адресу пока не подтверждён.")
