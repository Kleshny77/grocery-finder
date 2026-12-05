"""Short-lived successful CDN checks, independent of any product or branch."""

from collections import OrderedDict
from datetime import datetime, timezone
from math import isfinite
from time import monotonic

from .offer_state import evidence_age
from .product_media import verified_photo


_MAX_URL_LENGTH = 4096
_MAX_TIMESTAMP_LENGTH = 64


class MagnitPhotoCache:
    def __init__(self, *, max_entries: int = 256, ttl_seconds: float = 300):
        if type(max_entries) is not int or max_entries < 1 or not isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError('Photo cache limits must be positive')
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._entries: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def lookup(self, url: str, *, not_before: str | None = None,
               as_of: datetime | None = None) -> dict | None:
        entry = self._entries.get(url)
        if entry is None:
            return None
        deadline, proof = entry
        clock = as_of or datetime.now(timezone.utc)
        age = evidence_age(proof['checked_at'], as_of=clock)
        if monotonic() > deadline or age is None or age > self._ttl_seconds:
            self.discard(url)
            return None
        if age < 0:
            return None
        if not_before is not None:
            minimum_age = evidence_age(not_before, as_of=clock)
            if minimum_age is None or age > minimum_age:
                return None
        self._entries.move_to_end(url)
        return proof.copy()

    def remember(self, url: str, photo: dict, *, as_of: datetime | None = None) -> bool:
        if not isinstance(url, str) or len(url) > _MAX_URL_LENGTH:
            return False
        proof = verified_photo('magnit', photo)
        if proof is None or proof['url'] != url or len(proof['checked_at']) > _MAX_TIMESTAMP_LENGTH:
            return False
        clock = as_of or datetime.now(timezone.utc)
        age = evidence_age(proof['checked_at'], as_of=clock)
        if age is None or not 0 <= age <= self._ttl_seconds:
            return False
        current = monotonic()
        if (previous := self._entries.get(url)) and current <= previous[0]:
            previous_age = evidence_age(previous[1]['checked_at'], as_of=clock)
            if previous_age is not None and previous_age <= age:
                return False
        deadline = current + self._ttl_seconds - age
        self._entries[url] = deadline, proof
        self._entries.move_to_end(url)
        if len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return True

    def discard(self, url: str) -> None:
        self._entries.pop(url, None)
