"""Public product routes, separate from price evidence and store selection."""
import re
from urllib.parse import urlencode, urlsplit


def globus_product_path(value):
    """Canonical product path from the seller's feed or public page."""
    if not isinstance(value, str) or not 1 <= len(value) <= 500 or any(char.isspace() for char in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.query or parts.fragment or parts.netloc and (parts.scheme, parts.netloc) != ("https", "www.globus.ru"):
        return None
    if (parts.scheme and not parts.netloc or value.startswith("//")
            or not re.fullmatch(r"/products/[A-Za-z0-9][A-Za-z0-9._-]+/?", parts.path)):
        return None
    return parts.path.rstrip("/") + "/"


def pyaterochka_product_url(product_id):
    """The native product route redirects the PLU to its current canonical slug.

    This opens product media; it does not select a store or prove its price.
    """
    product_id = str(product_id)
    if not re.fullmatch(r'[0-9]{2,14}', product_id):
        return None
    return f'https://5ka.ru/product/{product_id}/'


def live_pyaterochka_url(product_id, store_id):
    if not re.fullmatch(r'[0-9]{2,14}', str(product_id)) or not re.fullmatch(r'[A-Z0-9]{4}', str(store_id)):
        return None
    return f'http://127.0.0.1:8847/products/pyaterochka/{product_id}?store={store_id}'


def live_magnit_url(product_id, store_id, request, store_type=None):
    from .zones import ZONES
    if not re.fullmatch(r'[0-9]{2,14}', str(product_id)) or request.location.radius_m > 3000:
        return None
    zone = next((name for name, location in ZONES.items()
        if abs(request.location.latitude - location['latitude']) < .000001
        and abs(request.location.longitude - location['longitude']) < .000001), None)
    if zone is None:
        return None
    query = urlencode({'radius_m': request.location.radius_m, 'zone': zone, 'store': str(store_id)})
    if store_type and str(store_type) != '1':
        query += '&' + urlencode({'store_type': str(store_type)})
    return f'http://127.0.0.1:8847/products/magnit/{product_id}?{query}'


def magnit_product_url(product_id, store_id, store_type, data):
    """Use the retailer's SEO path; a URL does not prove browser store context."""
    product_id, store_id, store_type = str(product_id), str(store_id), str(store_type)
    if not product_id.isdigit() or not store_id.isdigit() or store_type not in {'1', '2', '3', '5', '6', '8', '9', '13', '16'}:
        return None
    slug = data.get('seoCode')
    if not isinstance(slug, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', slug):
        page = urlsplit(str(data.get('pageUrl') or ''))
        match = re.fullmatch(r'/product/' + re.escape(product_id) + r'-([a-zA-Z0-9_-]+)/?', page.path)
        slug = match[1] if page.scheme == 'https' and page.netloc == 'magnit.ru' and match else None
    if not slug:
        return None
    query = urlencode({'shopCode': store_id, 'shopType': store_type, 'catalogType': '1'})
    return f'https://magnit.ru/product/{product_id}-{slug}?{query}'
