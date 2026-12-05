"""Exact native routes allowed by the anonymous Perekrestok worker."""
import re
from pathlib import Path


SITE_ORIGIN = 'https://www.perekrestok.ru'
API_VERSION = r'[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}'
CUSTOMER_API = re.compile(re.escape(SITE_ORIGIN) + r'/api/customer/(' + API_VERSION + r')/')


def customer_api_version(url):
    match = CUSTOMER_API.match(url)
    return match[1] if match else None


def allowed_route(route, method="GET", body=None):
    if not isinstance(route, str):
        return False
    if method == "GET":
        if (route == "catalog" or re.fullmatch(r"catalog/category/feed/[1-9][0-9]{0,11}", route)
                or re.fullmatch(r"catalog/product/plu[1-9][0-9]{0,13}", route)):
            return body is None
        return re.fullmatch(r"(?:shop/(?:points|[0-9]+)|user/current)", route) is not None
    if method == "PUT":
        return re.fullmatch(r"delivery/mode/pickup/[0-9]+", route) is not None
    return method == "POST" and route == "catalog/product/feed" and isinstance(body, dict)


def worker_runtime(argv, default):
    # Older launchers pass only the browser argument.
    return Path(argv[2]).expanduser().resolve() if len(argv) > 2 else default
