"""Product image metadata tied to the retailer's exact item."""
import asyncio
from email.utils import parsedate_to_datetime
import hashlib
import io
import math
import re
import time
import warnings
from urllib.parse import parse_qsl, urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

from .market import canonical_text
from .models import now
from .normalize import amount_from_name, assorted_product


PHOTO_HOSTS = {
    'magnit': {'images-foodtech.magnit.ru'},
    'pyaterochka': {'catalog-images.x5static.net'},
    'perekrestok': {'tsx.x5static.net', 'catalog-images.x5static.net'},
    'lenta': {'cdn.api.lenta.com'},
    'dixy': {'dixy.ru'},
    'magnolia': {'shop.mgnl.ru'},
    'globus': {'image.globus.ru'},
    'ozon_fresh': {'ir.ozone.ru'},
    'amwine': {'amwine.ru'},
    'bristol': {'api.mobile.bristol.ru'},
    'krasnoe_beloe': {'img.retail-kb.kbapp.ru'},
    'winelab': {'jmrkpxyvei.a.trbcdn.net'},
}
WINELAB_IMAGE_PATH = re.compile(r'/medias/([0-9]{1,12})(?:-[0-9]+)?(?:\.(?:png|jpe?g|webp))?-300Wx300H')
WINELAB_PHOTO_PAUSE = 'winelab_photos'
MAX_PHOTO_BYTES = 4 * 1024 * 1024
MAX_PHOTO_PIXELS = 8_000_000
PHOTO_TIMEOUT_SECONDS = 15
PHOTO_FORMATS = {'image/jpeg': 'JPEG', 'image/png': 'PNG', 'image/webp': 'WEBP'}
PHOTO_RECHECK_SECONDS = 24 * 3600


def image_retry_after(error, *, cooldown):
    clock = time.time()
    retry = error.response.headers.get('Retry-After','')
    default = clock+cooldown
    if not retry:
        return default
    try:
        stamp = clock+int(retry) if retry.isascii() and retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
        return max(default,stamp) if math.isfinite(stamp) else default
    except (OverflowError, OSError, TypeError, ValueError):
        return default


def _decoded_photo(data, mime):
    try:
        formats = (PHOTO_FORMATS[mime],)
        # Pillow accepts a PNG with a truncated IEND CRC after decoding its pixels.
        if mime == 'image/png' and not data.endswith(b'\0\0\0\0IEND\xaeB`\x82'):
            return False
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data),formats=formats) as photo:
                if (photo.format != PHOTO_FORMATS[mime] or photo.width*photo.height > MAX_PHOTO_PIXELS
                        or getattr(photo, 'is_animated', False) or getattr(photo, 'n_frames', 1) != 1):
                    return False
                photo.verify()
            with Image.open(io.BytesIO(data),formats=formats) as photo:
                photo.load()
        return True
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        return False


def _bristol_photo_redirect(url):
    """A transient native blob target; never used as saved product metadata."""
    if not isinstance(url, str):
        return None
    try:
        p = urlsplit(url)
        if (p.scheme != 'https' or p.hostname != 'prod-cdn.mobile.bristol.ru'
                or p.username or p.password or p.port not in (None, 443) or p.fragment
                or not re.fullmatch(r'/images/[a-z0-9]{28}', p.path)):
            return None
        params = parse_qsl(p.query, keep_blank_values=True, strict_parsing=True)
        required = {'X-Amz-Algorithm', 'X-Amz-Credential', 'X-Amz-Date', 'X-Amz-Expires',
                    'X-Amz-Signature', 'X-Amz-SignedHeaders'}
        keys = [key for key, _ in params]
        if (not required.issubset(keys) or len(keys) != len(set(keys))
                or not set(keys).issubset(required | {'response-content-disposition', 'response-content-type'})
                or any(not value for _, value in params)):
            return None
        return url
    except ValueError:
        return None


async def verify_photo(http, source, url):
    """Bounded public-image reads; callers own the request budget.

    Static images must fully decode within the pixel cap and match their declared MIME.
    Access refusals propagate so a batch cannot continue probing the same source.
    Bristol alone permits one validated native blob redirect (at most two requests).
    """
    def result(state, **fields):
        return {'state': state, 'checked_at': now(), **fields}
    if not (allowed := image_url(source, url)):
        return result('invalid_image')
    try:
        async with asyncio.timeout(PHOTO_TIMEOUT_SECONDS):
            target = allowed
            for hop in range(2 if source == 'bristol' else 1):
                async with http.stream('GET', target, follow_redirects=False, timeout=httpx.Timeout(10, connect=5),
                                       headers={'Accept': 'image/jpeg,image/png,image/webp', 'Accept-Encoding': 'identity'}) as response:
                    if (response.status_code in (401, 403, 429)
                            or source == 'magnit' and response.status_code in (407, 451, 503)
                            or 'retry-after' in response.headers):
                        raise httpx.HTTPStatusError('Image source refused verification', request=response.request, response=response)
                    if source == 'bristol' and hop == 0 and response.status_code == 302:
                        target = _bristol_photo_redirect(response.headers.get('location'))
                        if target is None:
                            return result('unverified')
                        continue
                    if response.status_code in (404, 410):
                        return result('not_found')
                    if response.status_code != 200 or response.headers.get('content-encoding', 'identity').lower() != 'identity':
                        return result('unverified')
                    mime = response.headers.get('content-type', '').partition(';')[0].strip().lower()
                    length = response.headers.get('content-length', '')
                    if mime not in PHOTO_FORMATS or length.isdecimal() and int(length) > MAX_PHOTO_BYTES:
                        return result('invalid_image')
                    body = bytearray()
                    if response.is_stream_consumed:
                        body.extend(response.content[:MAX_PHOTO_BYTES+1])
                    else:
                        async for chunk in response.aiter_raw(chunk_size=65536):
                            if len(body)+len(chunk) > MAX_PHOTO_BYTES:
                                return result('invalid_image')
                            body.extend(chunk)
                    if len(body) > MAX_PHOTO_BYTES or not await asyncio.to_thread(_decoded_photo, body, mime):
                        return result('invalid_image')
                    return result('working', url=allowed, mime=mime, sha256=hashlib.sha256(body).hexdigest())
    except httpx.TimeoutException:
        raise
    except httpx.RequestError:
        return result('unverified')


def image_url(source, url):
    if not isinstance(url,str) or not url:
        return None
    try:
        p=urlsplit(url)
        if source == 'dixy' and not p.path.startswith('/upload/iblock/'):
            return None
        if source == 'magnolia' and not p.path.startswith(('/upload/iblock/', '/upload/resize_cache/iblock/')):
            return None
        if source == 'globus' and not p.path.startswith('/mobile/'):
            return None
        if source == 'amwine' and (p.query or p.fragment or not re.fullmatch(
                r'/upload/(?:iblock/[a-f0-9]{3}/|resize_cache/iblock/[a-f0-9]{3}/[0-9]+_[0-9]+_[01]/)'
                r'[a-zA-Z0-9_-]+\.(?:png|jpe?g|webp)', p.path, re.I)):
            return None
        if source == 'bristol' and (p.query or p.fragment or not re.fullmatch(
                r'/rails/active_storage/blobs/redirect/[A-Za-z0-9_=-]+--[a-f0-9]{40}/'
                r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\.(?:webp|png|jpe?g)',p.path,re.I)):
            return None
        if source == 'krasnoe_beloe' and (p.query or p.fragment or not re.fullmatch(
                r'/i/[0-9a-f]{32}/[0-9]{2,4}x[0-9]{2,4}/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{32}\.jpg', p.path)):
            return None
        if source == 'winelab' and (p.fragment or not WINELAB_IMAGE_PATH.fullmatch(p.path)
                or not re.fullmatch(r'context=[A-Za-z0-9_-]{1,512}={0,2}', p.query)):
            return None
        if (p.scheme=='https' and p.hostname in PHOTO_HOSTS.get(source,())
                and not (p.username or p.password) and p.port in (None,443)):
            return url
    except ValueError:
        pass
    return None


def winelab_image_sku(url):
    if safe := image_url('winelab', url):
        return WINELAB_IMAGE_PATH.fullmatch(urlsplit(safe).path)[1]
    return None


def verified_photo(source, photo):
    from .offer_state import evidence_age

    fields = ('state','url','mime','sha256','checked_at')
    if (isinstance(photo,dict) and photo.get('state') == 'working'
            and image_url(source,photo.get('url')) is not None
            and isinstance(photo.get('mime'),str) and photo['mime'] in PHOTO_FORMATS
            and isinstance(photo.get('sha256'),str) and re.fullmatch(r'[a-f0-9]{64}',photo['sha256'])
            and evidence_age(photo.get('checked_at')) is not None):
        return {key:photo[key] for key in fields}
    return None


def gallery_urls(data):
    return [entry.get('url') for entry in data.get('gallery') or []
            if isinstance(entry,dict) and entry.get('type')=='IMAGE']


def x5_image_urls(data):
    media = data.get('media')
    links = data.get('image_links') or (media.get('image_links') if isinstance(media,dict) else None)
    urls=(links.get('normal') or links.get('small')) if isinstance(links,dict) else None
    return [urls] if isinstance(urls,str) else urls if isinstance(urls,list) else []


def package_matches(offer, sku, title, *, package_measure=None):
    if offer.source == 'globus' and assorted_product(offer.name):
        return False
    if str(sku)!=str(offer.catalog_product_id or offer.id) or canonical_text(title)!=canonical_text(offer.name):
        return False
    amount,unit=amount_from_name(title)
    if offer.source == 'krasnoe_beloe':
        if (assorted_product(offer.name) or not isinstance(package_measure, str)
                or not re.fullmatch(r'\d+(?:[.,]\d+)?\s*(?:кг|г|мл|л|шт)\.?', package_measure.strip().lower())):
            return False
        measured = amount_from_name(package_measure)
        return (offer.amount is not None and offer.amount > 0
                and measured == (offer.amount, offer.amount_unit) and (amount is None or measured == (amount, unit)))
    return offer.amount is None or (amount,unit)==(offer.amount,offer.amount_unit)


def photo_binding(offer, sku, title, urls, stamp, *, package_measure=None):
    if not package_matches(offer,sku,title,package_measure=package_measure):
        return None
    verified=list(dict.fromkeys(u for candidate in urls if (u:=image_url(offer.source,candidate))))
    if offer.source == 'winelab':
        verified = [url for url in verified if winelab_image_sku(url)==str(sku)]
    if verified:
        binding = {'source':offer.source,'sku':str(sku),'name':title,'images':verified[:10],
                   'observed_at':stamp,'status':'exact_package'}
        if offer.source == 'krasnoe_beloe':
            binding['package_measure'] = package_measure
        return binding
    return None


def saved_photo(offer):
    raw=offer.metrics.get('product_photo') or {}
    if not isinstance(raw,dict) or raw.get('source')!=offer.source:
        return None
    title, urls = raw.get('name'), raw.get('images')
    if not isinstance(title,str) or not isinstance(urls,(list,tuple)):
        return None
    binding = photo_binding(offer,raw.get('sku'),title,urls,raw.get('observed_at'),
                            package_measure=raw.get('package_measure'))
    if binding and (proof := verified_photo(offer.source,raw.get('verification'))) and proof['url'] in binding['images']:
        binding['verification'] = proof
    return binding


def attach_photo(offer,sku,title,urls,stamp,*,package_measure=None):
    if binding:=photo_binding(offer,sku,title,urls,stamp,package_measure=package_measure):
        offer.metrics['product_photo']=binding
