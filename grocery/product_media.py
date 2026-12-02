"""Product image metadata tied to the retailer's exact item."""
from urllib.parse import urlsplit

from .market import canonical_text
from .normalize import amount_from_name


PHOTO_HOSTS = {
    'magnit': {'images-foodtech.magnit.ru'},
    'pyaterochka': {'catalog-images.x5static.net'},
    'perekrestok': {'tsx.x5static.net', 'catalog-images.x5static.net'},
    'lenta': {'cdn.api.lenta.com'},
    'dixy': {'dixy.ru'},
    'magnolia': {'shop.mgnl.ru'},
}


def image_url(source, url):
    if not isinstance(url,str) or not url:
        return None
    try:
        p=urlsplit(url)
        if source in {'dixy','magnolia'} and not p.path.startswith('/upload/iblock/'):
            return None
        if (p.scheme=='https' and p.hostname in PHOTO_HOSTS.get(source,())
                and not (p.username or p.password) and p.port in (None,443)):
            return url
    except ValueError:
        pass
    return None


def gallery_urls(data):
    return [entry.get('url') for entry in data.get('gallery') or []
            if isinstance(entry,dict) and entry.get('type')=='IMAGE']


def x5_image_urls(data):
    links=data.get('image_links') or (data.get('media') or {}).get('image_links') or {}
    urls=(links.get('normal') or links.get('small')) if isinstance(links,dict) else None
    return [urls] if isinstance(urls,str) else urls if isinstance(urls,list) else []


def package_matches(offer, sku, title):
    if str(sku)!=str(offer.catalog_product_id or offer.id) or canonical_text(title)!=canonical_text(offer.name):
        return False
    amount,unit=amount_from_name(title)
    return offer.amount is None or (amount,unit)==(offer.amount,offer.amount_unit)


def photo_binding(offer, sku, title, urls, stamp):
    if not package_matches(offer,sku,title):
        return None
    verified=list(dict.fromkeys(u for candidate in urls if (u:=image_url(offer.source,candidate))))
    if verified:
        return {'source':offer.source,'sku':str(sku),'name':title,'images':verified[:10],
                'observed_at':stamp,'status':'exact_package'}
    return None


def saved_photo(offer):
    raw=offer.metrics.get('product_photo') or {}
    if raw.get('source')!=offer.source:
        return None
    return photo_binding(offer,raw.get('sku'),raw.get('name'),raw.get('images') or [],raw.get('observed_at'))


def attach_photo(offer,sku,title,urls,stamp):
    if binding:=photo_binding(offer,sku,title,urls,stamp):
        offer.metrics['product_photo']=binding
