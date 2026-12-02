"""Limit disk writes by isolated catalog browser profiles."""

DISK_CACHE_BYTES = 32 * 1024 * 1024


def limit_firefox_cache(options):
    prefs = options.setdefault("firefox_user_prefs", {})
    prefs["browser.cache.disk.smart_size.enabled"] = False
    prefs["browser.cache.disk.capacity"] = DISK_CACHE_BYTES // 1024
