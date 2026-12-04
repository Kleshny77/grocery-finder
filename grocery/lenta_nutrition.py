"""Keep conflicting nutrition readings separate from an offer's label."""
from contextlib import closing
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit

from .catalog_progress import card_observed_time
from .lenta import PICKUP_CHANNEL
from .lenta_photos import LentaPhotos, photo_identity
from .models import now
from .product_media import saved_photo


NUTRIENTS = ('kcal','protein','fat','carbs')


def reading(values):
    if not isinstance(values,dict) or values.get('basis') not in {'100g','100ml'}:
        raise ValueError('Укажите подтверждённую основу КБЖУ.')
    if values.keys() - {'basis',*NUTRIENTS}:
        raise ValueError('В наблюдении есть неизвестные поля КБЖУ.')
    present = {key:values[key] for key in NUTRIENTS if values.get(key) is not None}
    if not present or any(type(v) not in (int,float) or not isfinite(v) or v<0 for v in present.values()):
        raise ValueError('В наблюдении нет допустимых значений КБЖУ.')
    return {'basis':values['basis'],**present}


def published_reading(sku, data, recorded_at):
    if not isinstance(data,dict):
        raise ValueError('Некорректное наблюдение публичной карточки.')
    url, seen_at = data.get('source_url'), data.get('read_at')
    seen = card_observed_time(seen_at)
    if not isinstance(url,str) or seen is None or seen>recorded_at or type(data.get('archived')) is not bool:
        raise ValueError('Публичной карточке нужны URL и время чтения.')
    parsed = urlsplit(url)
    if (parsed.scheme!='https' or parsed.netloc!='lenta.com' or parsed.query or parsed.fragment
            or not re.fullmatch(rf'/product/[a-z0-9-]+-{re.escape(sku)}/',parsed.path)):
        raise ValueError('URL публичной карточки не подтверждает артикул «Ленты».')
    return {'source':'published_catalog','source_url':url,'read_at':seen_at,
            'archived':data['archived'],'values':reading(data.get('values'))}


def disputed_fields(pictured, published):
    return [key for key in NUTRIENTS if key in pictured and any(
        values['basis']==pictured['basis'] and key in values and values[key]!=pictured[key]
        for values in (observation['values'] for observation in published))]


class LentaNutritionEvidence:
    def __init__(self, runtime):
        self.path = Path(runtime)/'lenta-nutrition.sqlite3'

    def record(self, store_id, sku, photo_url, photo_sha256, pictured, published):
        proof = LentaPhotos(self.path.parent).label_photo(store_id,sku,photo_url,photo_sha256)
        if not proof:
            raise ValueError('Нет действующего доказательства для этой фотографии и филиала.')
        identity, photo = proof
        values = reading(pictured)
        if not isinstance(published,list) or not 1<=len(published)<=8:
            raise ValueError('Нужно от одного до восьми наблюдений публичной карточки.')
        records = [published_reading(sku,item,time.time()) for item in published]
        fields = disputed_fields(values,records)
        if not fields:
            raise ValueError('На совпадающей основе КБЖУ не расходится.')
        stamp = now()
        label = {'source':'package_photo','photo':photo,'read_at':stamp,'values':values}
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS conflicts(
                identity TEXT NOT NULL, url TEXT NOT NULL, digest TEXT NOT NULL,
                pictured TEXT NOT NULL, published TEXT NOT NULL, recorded_at TEXT NOT NULL,
                PRIMARY KEY(identity,url,digest,pictured,published))''')
            changed = db.execute('''INSERT OR IGNORE INTO conflicts VALUES(?,?,?,?,?,?)''',
                (identity,photo['url'],photo['sha256'],json.dumps(values,sort_keys=True),
                 json.dumps(records,sort_keys=True),stamp)).rowcount
        return {'inserted':bool(changed),'state':'conflicting','different_fields':fields,
                'package_photo':label,'published_cards':records}

    def lookup(self, keys, photos):
        if not keys or not self.path.is_file():
            return {}
        read_at = time.time()
        found = {}
        processed = set()
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                for start in range(0,len(keys),100):
                    window = keys[start:start+100]
                    placeholders = ','.join('?' for _ in window)
                    rows = db.execute(f'''SELECT identity,url,digest,pictured,published,recorded_at FROM conflicts
                        WHERE identity IN ({placeholders}) ORDER BY recorded_at DESC''',window)
                    for key,url,digest,pictured,published,stamp in rows:
                        anchor = (key,url,digest)
                        photo = photos.get(anchor)
                        dated = card_observed_time(stamp)
                        if not photo or anchor in processed or dated is None or dated>read_at:
                            continue
                        try:
                            values = reading(json.loads(pictured))
                            sku = json.loads(key)[2]
                            cards = [published_reading(sku,card,dated) for card in json.loads(published)]
                        except (TypeError,ValueError,IndexError,OverflowError):
                            continue
                        if fields := disputed_fields(values,cards):
                            processed.add(anchor)
                            found.setdefault(key,[]).append({'state':'conflicting','different_fields':fields,
                                'package_photo':{'source':'package_photo','photo':photo,'read_at':stamp,'values':values},
                                'published_cards':cards})
        except (OSError,sqlite3.Error):
            return {}
        return found

    def apply_offers(self, offers):
        identities = [photo_identity(offer) for offer in offers] if self.path.is_file() else [None]*len(offers)
        keys = list(dict.fromkeys(key for key in identities if key))
        verified = LentaPhotos(self.path.parent).lookup(keys,time.time())
        photos = {(key,photo['url'],photo['sha256']):photo for key,proofs in verified.items() for photo in proofs}
        conflicts = self.lookup(keys,photos)
        return [apply_conflict(offer,conflicts.get(key,())) for offer,key in zip(offers,identities,strict=True)]


def apply_conflict(offer, conflicts):
    if offer.source != 'lenta' or offer.sales_channel != PICKUP_CHANNEL:
        return offer
    urls = (saved_photo(offer) or {}).get('images',()) if conflicts else ()
    evidence = next((item for item in conflicts if item['package_photo']['photo']['url'] in urls),None)
    if evidence == offer.metrics.get('nutrition_evidence'):
        return offer
    metrics = {key:value for key,value in offer.metrics.items() if key!='nutrition_evidence'}
    if evidence:
        metrics['nutrition_evidence'] = evidence
    return offer.model_copy(update={'metrics':metrics})
