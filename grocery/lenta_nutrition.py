"""Compare published nutrition with an exact Lenta label or gallery panel."""
from contextlib import closing
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit

from .catalog_progress import card_observed_time
from .lenta import NUTRITION_MISSING_WARNING, PICKUP_CHANNEL
from .lenta_photos import LentaPhotos, photo_identity
from .models import Nutrition, now
from .product_media import saved_photo


NUTRIENTS = ('kcal','protein','fat','carbs')
FIELD_SCOPE = 'lenta_product_label'
PUBLISHED_SCOPE = 'lenta_published_product_nutrition'
OBSERVATION_TABLES = {'conflicting':'conflicts','agree':'agreements','published_agree':'published_agreements'}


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


def readings_agree(pictured, published):
    return bool(published and all(field in pictured for field in NUTRIENTS)
                and all(item['values']==pictured for item in published))


def manufacturer_reading(data, clock):
    if not isinstance(data,dict):
        raise ValueError('Некорректное наблюдение производителя.')
    address, stamp = data.get('source_url'), data.get('read_at')
    url = urlsplit(address) if isinstance(address,str) else None
    seen = card_observed_time(stamp)
    if (url is None or url.scheme!='https' or not url.hostname or url.username or url.password
            or url.hostname.endswith(('.lenta.com', '.lenta.ru')) or url.hostname in {'lenta.com','lenta.ru'}
            or url.port not in (None,443) or url.query or url.fragment or not url.path.strip('/')
            or seen is None or seen>clock):
        raise ValueError('Для сверки нужна публичная карточка производителя и время чтения.')
    return {'source':'manufacturer_catalog','source_url':address,'read_at':stamp,'values':reading(data.get('values'))}


def nutrition_panel(evidence):
    return evidence.get('catalog_panel') or evidence['package_photo']


class LentaNutritionEvidence:
    def __init__(self, runtime):
        self.path = Path(runtime)/'lenta-nutrition.sqlite3'

    def record(self, store_id, sku, photo_url, photo_sha256, pictured, published):
        return self._record('conflicting',store_id,sku,photo_url,photo_sha256,pictured,published)

    def record_agreement(self, store_id, sku, photo_url, photo_sha256, pictured, published):
        return self._record('agree',store_id,sku,photo_url,photo_sha256,pictured,published)

    def record_published_agreement(self, store_id, sku, photo_url, photo_sha256, pictured, published, manufacturer):
        """Store an operator-verified product panel with independent manufacturer corroboration."""
        return self._record('published_agree',store_id,sku,photo_url,photo_sha256,pictured,published,
                            catalog_panel=True,manufacturer=manufacturer)

    def record_published_conflict(self, store_id, sku, photo_url, photo_sha256, pictured, published, manufacturer):
        return self._record('conflicting',store_id,sku,photo_url,photo_sha256,pictured,published,
                            catalog_panel=True,manufacturer=manufacturer)

    def _record(self, state, store_id, sku, photo_url, photo_sha256, pictured, published, *,
                catalog_panel=False, manufacturer=None):
        proof = LentaPhotos(self.path.parent).label_photo(store_id,sku,photo_url,photo_sha256)
        if not proof:
            raise ValueError('Нет действующего доказательства для этой фотографии и филиала.')
        identity, photo = proof
        values = reading(pictured)
        if not isinstance(published,list) or not 1<=len(published)<=8:
            raise ValueError('Нужно от одного до восьми наблюдений публичной карточки.')
        records = [published_reading(sku,item,time.time()) for item in published]
        if catalog_panel:
            records.append(manufacturer_reading(manufacturer,time.time()))
        fields = disputed_fields(values,records)
        if state=='conflicting' and not fields:
            raise ValueError('На совпадающей основе КБЖУ не расходится.')
        if state in {'agree','published_agree'} and not readings_agree(values,records):
            raise ValueError('Для подтверждения должны совпасть все четыре значения КБЖУ на одной основе.')
        stamp = now()
        panel_key = 'catalog_panel' if catalog_panel else 'package_photo'
        label = {'source':panel_key,'photo':photo,'read_at':stamp,'values':values}
        table = OBSERVATION_TABLES[state]
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute(f'''CREATE TABLE IF NOT EXISTS {table}(
                identity TEXT NOT NULL, url TEXT NOT NULL, digest TEXT NOT NULL,
                pictured TEXT NOT NULL, published TEXT NOT NULL, recorded_at TEXT NOT NULL,
                PRIMARY KEY(identity,url,digest,pictured,published))''')
            changed = db.execute(f'''INSERT OR IGNORE INTO {table} VALUES(?,?,?,?,?,?)''',
                (identity,photo['url'],photo['sha256'],json.dumps(values,sort_keys=True),
                 json.dumps(records,sort_keys=True),stamp)).rowcount
        return {'inserted':bool(changed),'state':state,'different_fields':fields,
                panel_key:label,'published_cards':records}

    def lookup(self, keys, photos):
        if not keys or not self.path.is_file():
            return {}
        read_at = time.time()
        found = {}
        processed = set()
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=0.1)) as db:
                existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for state,table in OBSERVATION_TABLES.items():
                    if table not in existing:
                        continue
                    for start in range(0,len(keys),100):
                        window = keys[start:start+100]
                        placeholders = ','.join('?' for _ in window)
                        rows = db.execute(f'''SELECT identity,url,digest,pictured,published,recorded_at FROM {table}
                            WHERE identity IN ({placeholders}) ORDER BY recorded_at DESC''',window)
                        for row in rows:
                            key,url,digest,*_ = row
                            anchor = (key,url,digest)
                            photo = photos.get(anchor)
                            if not photo or not (evidence := read_observation(row,state,photo,read_at)):
                                continue
                            values = nutrition_panel(evidence)['values']
                            proof_key = (state,anchor,tuple(sorted(values.items())) if state in {'agree','published_agree'} else None)
                            if proof_key not in processed:
                                processed.add(proof_key)
                                found.setdefault(key,[]).append(evidence)
        except (OSError,sqlite3.Error):
            return {}
        return found

    def apply_offers(self, offers):
        identities = [photo_identity(offer) for offer in offers] if self.path.is_file() else [None]*len(offers)
        keys = list(dict.fromkeys(key for key in identities if key))
        verified = LentaPhotos(self.path.parent).lookup(keys,time.time())
        photos = {(key,photo['url'],photo['sha256']):photo for key,proofs in verified.items() for photo in proofs}
        evidence = self.lookup(keys,photos)
        return [apply_evidence(offer,evidence.get(key,())) for offer,key in zip(offers,identities,strict=True)]


def read_observation(row, state, photo, read_at):
    key, _, _, pictured, published, stamp = row
    dated = card_observed_time(stamp)
    if dated is None or dated>read_at:
        return None
    try:
        values = reading(json.loads(pictured))
        sku = json.loads(key)[2]
        raw_cards = json.loads(published)
        if not isinstance(raw_cards,list) or not raw_cards:
            return None
        catalog_panel = (len(raw_cards)>1 and isinstance(raw_cards[-1],dict)
                         and raw_cards[-1].get('source')=='manufacturer_catalog')
        if (state=='published_agree' and not catalog_panel) or (state=='agree' and catalog_panel):
            return None
        if catalog_panel:
            cards = [published_reading(sku,card,dated) for card in raw_cards[:-1]]
            cards.append(manufacturer_reading(raw_cards[-1],dated))
        else:
            cards = [published_reading(sku,card,dated) for card in raw_cards]
    except (TypeError,ValueError,IndexError,OverflowError):
        return None
    fields = disputed_fields(values,cards)
    if (state=='conflicting' and fields) or (state in {'agree','published_agree'} and readings_agree(values,cards)):
        panel_key = 'catalog_panel' if catalog_panel else 'package_photo'
        return {'state':state,'different_fields':fields,
                panel_key:{'source':panel_key,'photo':photo,'read_at':stamp,'values':values},
                'published_cards':cards}
    return None


def apply_evidence(offer, observations):
    if offer.source != 'lenta' or offer.sales_channel != PICKUP_CHANNEL:
        return offer
    urls = (saved_photo(offer) or {}).get('images',()) if observations else ()
    current = [item for item in observations if nutrition_panel(item)['photo']['url'] in urls]
    evidence = select_observation(current)
    metrics = {key:value for key,value in offer.metrics.items() if key!='nutrition_evidence'}
    nutrition = offer.nutrition
    warnings = offer.warnings
    origin = metrics.get('nutrition_observation')
    if isinstance(origin,dict) and origin.get('scope') in {FIELD_SCOPE,PUBLISHED_SCOPE}:
        metrics.pop('nutrition_observation')
        nutrition = Nutrition()
        if NUTRITION_MISSING_WARNING not in warnings:
            warnings = [*warnings,NUTRITION_MISSING_WARNING]
    if evidence:
        metrics['nutrition_evidence'] = evidence
        if (evidence['state'] in {'agree','published_agree'} and nutrition.basis=='unknown'
                and all(getattr(nutrition,field) is None for field in NUTRIENTS)):
            label = nutrition_panel(evidence)
            photo = label['photo']
            nutrition = Nutrition(**label['values'])
            scope = PUBLISHED_SCOPE if evidence['state']=='published_agree' else FIELD_SCOPE
            metrics['nutrition_observation'] = {'scope':scope,'source_url':photo['url'],
                'photo_sha256':photo['sha256'],'observed_at':label['read_at'],'cache_hit':True}
            warnings = [warning for warning in warnings if warning!=NUTRITION_MISSING_WARNING]
    if metrics == offer.metrics and nutrition == offer.nutrition and warnings == offer.warnings:
        return offer
    return offer.model_copy(update={'metrics':metrics,'nutrition':nutrition,'warnings':warnings})


def select_observation(current):
    if not current:
        return None
    if conflict := next((item for item in current if item['state']=='conflicting'),None):
        return conflict
    by_strength = sorted(reversed(current),key=lambda entry:entry['state']=='agree')
    panels = {tuple(sorted(nutrition_panel(entry)['values'].items())):entry for entry in by_strength}
    if len(panels)==1:
        return current[0]
    values = [dict(panel) for panel in panels]
    if len({panel['basis'] for panel in values})>1:
        fields = ['basis']
    else:
        fields = [key for key in NUTRIENTS if len({panel[key] for panel in values})>1]
    return {'state':'conflicting','different_fields':fields,'competing_labels':list(panels.values())}
