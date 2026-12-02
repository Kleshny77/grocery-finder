"""Migration-aware Okey entry; never duplicate Lenta as independent stock."""
from urllib.parse import urlparse

from .models import SourceResult

SITE = "https://www.okeydostavka.ru/"
MIGRATED_TO = "https://lenta.com/?web_platform=okey_web"


class Okey:
    id, name = "okey", "О’КЕЙ"

    def __init__(self, transport):
        self.t = transport

    async def search(self, req):
        response = await self.t.http.get(SITE, follow_redirects=True)
        host = (urlparse(str(response.url)).hostname or "").lower()
        if host in ("lenta.com", "www.lenta.com"):
            return SourceResult(source=self.id, status="disabled", message=
                "Официальный сайт доставки О’КЕЙ перевёл этот запрос в Ленту. Проверка ассортимента выполняется источником Лента; одни и те же предложения повторно не считаются.")
        if response.status_code in (401,403,429):
            return SourceResult(source=self.id, status="network_blocked", message=
                "Прямое соединение с доставкой О’КЕЙ заблокировано сайтом. При отдельной проверке официального сайта 13 ноября 2026 он перенаправлял в Ленту (lenta.com/?web_platform=okey_web). Лента проверяется отдельно, дубликаты не добавлены.")
        response.raise_for_status()
        return SourceResult(source=self.id, status="partial", message=
            "Сайт О’КЕЙ ответил без подтверждённого каталога магазина и адреса. Автоматически подменять его ассортиментом Ленты нельзя; требуется повторная проверка изменившегося канала.")
