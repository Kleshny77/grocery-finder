"""Share retailer access pauses across the scheduled Magnit catalog jobs."""

from email.utils import parsedate_to_datetime
import math
import time

from .catalog_queue import CatalogQueue, CURSOR_FAILURE_COOLDOWN


def record_publisher_pause(runtime, error):
    status = error.response.status_code
    retry = error.response.headers.get('Retry-After')
    if status not in {401,403,407,429,451,503} and not retry:
        return
    clock = time.time()
    deadline = clock + CURSOR_FAILURE_COOLDOWN
    if retry:
        try:
            requested = clock+int(retry) if retry.isascii() and retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
            if math.isfinite(requested):
                deadline = max(deadline, requested)
        except (OverflowError, OSError, TypeError, ValueError):
            pass
    CatalogQueue(runtime).pause_source('magnit', deadline)
