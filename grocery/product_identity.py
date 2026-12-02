"""Conservative product identity shared by review history and discovery."""
import json
import re
from .models import Offer
from .market import identity,canonical_text


def product_keys(value):
    o=value.model_dump() if isinstance(value,Offer) else value
    keys=[('sku',o['source'],str(o.get('catalog_product_id') or o['id'])),('rowid',o['source'],str(o['id']))]
    matched=identity(Offer.model_validate(o))
    if matched:keys.append(matched)
    # Exact names bridge native/publisher IDs within a chain only. Keep every
    # word and package dimension; never merge a flavour or a different size.
    tokens=tuple(sorted(re.findall(r'[a-zа-я0-9]+',canonical_text(o['name']))))
    if len(tokens)>=3:keys.append(('full_name',o['source'],tokens,o.get('amount'),o.get('amount_unit'),o.get('price_basis')))
    return [json.dumps(k,ensure_ascii=False,separators=(',',':')) for k in keys]


def same_product(first,second):
    return bool(set(product_keys(first)).intersection(product_keys(second)))


def excluded_by_review(offer,rows):
    for row in rows:
        if row.get('disposition')!='archive':continue
        # A bad deal or today's walk is not a permanent rejection of the product.
        if row.get('archive_reason') in {'bad_offer','not_today','bought'}:continue
        if same_product(offer,row['original']):return True
    return False
