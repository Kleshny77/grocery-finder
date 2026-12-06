"""Persist a publisher pause without changing the catalog or wishlist database."""

from contextlib import closing
from email.utils import parsedate_to_datetime
from math import isfinite
from pathlib import Path
import sqlite3
import time

from .catalog_queue import CURSOR_FAILURE_COOLDOWN


def publisher_retry_after(runtime, source):
    if runtime is None:
        return 0
    path = Path(runtime) / f'{source}-access-pause.sqlite3'
    if not path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            row = db.execute('SELECT retry_after FROM publisher_pause WHERE id=1').fetchone()
    except sqlite3.Error:
        return 0
    return row[0] if row else 0


def record_publisher_access_failure(runtime, source, error):
    status = error.response.status_code
    retry = error.response.headers.get('Retry-After')
    if status not in {401,403,407,429,451,503} and not retry:
        return False
    if runtime is None:
        return True
    clock = time.time()
    retry_after = clock + CURSOR_FAILURE_COOLDOWN
    if retry:
        try:
            requested = clock+int(retry) if retry.isascii() and retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
            if isfinite(requested):
                retry_after = max(retry_after, requested)
        except (OverflowError, OSError, TypeError, ValueError):
            pass
    path = Path(runtime) / f'{source}-access-pause.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS publisher_pause (id INTEGER PRIMARY KEY, retry_after REAL NOT NULL)')
        db.execute('INSERT INTO publisher_pause VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET '
                   'retry_after=max(retry_after, excluded.retry_after)', (retry_after,))
    return True
