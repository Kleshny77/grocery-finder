"""Classify the public storefront response without storing its body or incident IDs."""
import re
from html import unescape

from .models import SourceResult


def access_failure(source, name, response):
    code = response.status_code
    if code == 401:
        status, reason = "needs_login", "Для этого запроса требуется авторизация"
    elif code == 403:
        status, reason = "network_blocked", "Сайт отказал в доступе"
    elif code == 429:
        status, reason = "network_blocked", "Сайт временно ограничил частоту запросов"
    elif not 200 <= code < 300:
        status, reason = "error", "Сайт не вернул запрошенную страницу"
    else:
        if "json" in response.headers.get("content-type", "").lower():
            return None
        body = response.text[:18000]
        body = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", " ", body, flags=re.I | re.S)
        visible = " ".join(unescape(re.sub(r"<[^>]+>", " ", body)).lower().split())
        if not any(marker in visible for marker in ("разверните картинку", "if you are not a bot",
                   "подтвердите, что вы не робот", "похоже, нет соединения", "access denied", "доступ ограничен")):
            return None
        status, reason = "network_blocked", "Вместо каталога сайт вернул страницу ограничения доступа"
    return SourceResult(source=source, status=status, read_method="access_check",
        message=f"{name}. {reason} (HTTP {code}). Цены для выбранного адреса не получены.",
        browser_evidence={"http_status": code})
