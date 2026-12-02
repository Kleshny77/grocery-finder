"""Safe public failure categories. Never serialize arbitrary exception text."""
import asyncio
import httpx
from pydantic import ValidationError
from .transport import NeedsLogin, NetworkBlocked


def failure(exc):
    if isinstance(exc, NeedsLogin):
        return 'session', 'Нужно обновить авторизацию фонового подключения.'
    if isinstance(exc, NetworkBlocked):
        return 'access_check', 'Сайт ограничил фоновое чтение или требует проверку.'
    if isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)):
        return 'timeout', 'Магазин не ответил за отведённое время.'
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 401:
            return 'session', 'Нужно обновить авторизацию фонового подключения.'
        if code in {403, 429}:
            return 'access_check', 'Сайт ограничил фоновое чтение; автоматические повторы остановлены.'
        return 'temporary', 'Магазин временно не вернул каталог.'
    if isinstance(exc, httpx.RequestError):
        return 'connection', 'Не удалось соединиться с магазином.'
    if isinstance(exc, ValidationError):
        return 'invalid_data', 'Данные не соответствуют ожидаемому формату.'
    if isinstance(exc, ValueError):
        return 'invalid_request', 'Проверьте параметры запроса.'
    return 'internal', 'Не удалось обработать каталог; требуется проверка подключения.'
