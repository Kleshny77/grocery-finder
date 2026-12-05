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
from .lenta_photos import LentaPhotos, PHOTO_MAX_AGE, offer_target, stored_photo_identities
from .market import canonical_text
from .models import Nutrition, now
from .normalize import amount_from_name
from .product_media import saved_photo


NUTRIENTS = ('kcal','protein','fat','carbs')
FIELD_SCOPE = 'lenta_product_label'
PUBLISHED_SCOPE = 'lenta_published_product_nutrition'
PUBLIC_CARD_SCOPE = 'lenta_public_catalog_product_label'
PUBLIC_CARD_WARNING = 'КБЖУ опубликовано в публичной карточке «Ленты».'
MANUFACTURER_CARD_SCOPE = 'lenta_manufacturer_catalog_product_label'
MANUFACTURER_CARD_WARNING = 'КБЖУ опубликовано производителем для этой фасовки.'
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


def manufacturer_url(address):
    url = urlsplit(address) if isinstance(address,str) else None
    if (url is None or url.scheme!='https' or not url.hostname or url.username or url.password
            or url.hostname.endswith(('.lenta.com', '.lenta.ru')) or url.hostname in {'lenta.com','lenta.ru'}
            or url.port not in (None,443) or url.query or url.fragment or not url.path.strip('/')):
        raise ValueError('Нужен публичный URL материала производителя.')
    return address


def manufacturer_reading(data, clock):
    if not isinstance(data,dict):
        raise ValueError('Некорректное наблюдение производителя.')
    address, stamp = manufacturer_url(data.get('source_url')), data.get('read_at')
    seen = card_observed_time(stamp)
    if seen is None or seen>clock:
        raise ValueError('Для сверки нужна публичная карточка производителя и время чтения.')
    return {'source':'manufacturer_catalog','source_url':address,'read_at':stamp,'values':reading(data.get('values'))}


def exact_manufacturer_reading(data, clock):
    observation = manufacturer_reading(data,clock)
    if any(field not in observation['values'] for field in NUTRIENTS):
        raise ValueError('В наблюдении производителя нужны все четыре значения КБЖУ.')
    observation['basis_source_url'] = manufacturer_url(data.get('basis_source_url'))
    return observation


def nutrition_panel(evidence):
    return evidence.get('catalog_panel') or evidence['package_photo']


def catalog_variant(identity):
    variant = json.loads(identity)[2:]
    if variant[2] == 'package':
        variant[3] = float(variant[3])
    return json.dumps(variant)


def chart_disagreement(first, second):
    if first['basis'] != second['basis']:
        return ['basis']
    return [field for field in NUTRIENTS if first[field] != second[field]]


def merge_cards(cards):
    if not cards:
        return None
    first = cards[0]
    fields = sorted({field for card in cards[1:] for field in chart_disagreement(first['values'],card['values'])})
    return {'state':'conflicting','different_fields':fields,'published_cards':cards} if fields else first


def selected_manufacturer(card, urls):
    if not card:
        return None
    candidates = card['published_cards'] if card.get('state')=='conflicting' else [card]
    return merge_cards([entry for entry in candidates if entry['photo']['url'] in urls])


def matching_nutrition_donors(target, donors, local, card):
    urls = set(card.get('images',()))
    if target.images is not None:
        urls.intersection_update(target.images)
    digests = {}
    for photo in [*local, *(photo for _,photo in donors)]:
        digests.setdefault(photo['url'],set()).add(photo['sha256'])
    return [(origin,photo) for origin,photo in donors
            if photo['url'] in urls and len(digests[photo['url']])==1]


class LentaNutritionEvidence:
    def __init__(self, runtime):
        self.path = Path(runtime)/'lenta-nutrition.sqlite3'

    def record_public_card(self, target, card):
        return self.record_public_cards([(target,card)])[0]

    def record_public_cards(self, cards):
        clock = time.time()
        prepared = []
        for target,card in cards:
            try:
                identity = target.identity()
                if not identity or not isinstance(card,dict) or target.price_basis != 'package':
                    raise ValueError('Нужен точный фасованный товар из адресного раздела «Ленты».')
                name = card.get('published_name')
                if (not isinstance(name,str) or canonical_text(name) != canonical_text(target.name)
                        or amount_from_name(name) != (target.amount,target.amount_unit)):
                    raise ValueError('Название или размер упаковки не совпадает с публичной карточкой «Ленты».')
                observation = published_reading(target.id,card,clock)
                if any(field not in observation['values'] for field in NUTRIENTS):
                    raise ValueError('В публичной карточке нужны все четыре значения КБЖУ.')
                prepared.append((catalog_variant(identity),target.id,observation))
            except ValueError as error:
                raise ValueError(f'Артикул {target.id}. {error}') from error
        if not prepared:
            return []

        results = []
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS public_cards(
                variant TEXT NOT NULL, observed REAL NOT NULL, evidence TEXT NOT NULL,
                PRIMARY KEY(variant,observed,evidence))''')
            for key,sku,observation in prepared:
                observed = card_observed_time(observation['read_at'])
                saved = json.dumps(observation,ensure_ascii=False,sort_keys=True)
                changed = db.execute('INSERT OR IGNORE INTO public_cards VALUES(?,?,?)',(key,observed,saved)).rowcount
                results.append({'inserted':bool(changed),'sku':sku,**observation})
        return results

    def record_manufacturer_card(self, target, card):
        identity = target.identity()
        name = card.get('variant_name') if isinstance(card,dict) else None
        if (not identity or target.price_basis!='package' or not isinstance(name,str)
                or canonical_text(name)!=canonical_text(target.name)
                or amount_from_name(name)!=(target.amount,target.amount_unit)):
            raise ValueError('Нужна сверенная упаковка производителя и точный адресный вариант.')
        url, digest = card.get('photo_url'),card.get('photo_sha256')
        proof = LentaPhotos(self.path.parent).label_photo(target.store.id,target.id,url,digest)
        if (not proof or proof[0] not in stored_photo_identities([identity])
                or not target.relevant_proofs([proof[1]])):
            raise ValueError('Фотография упаковки должна быть подтверждена для этого филиала и варианта.')
        observation = exact_manufacturer_reading(card,time.time())
        observed = card_observed_time(observation['read_at'])
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS manufacturer_cards(
                identity TEXT NOT NULL, url TEXT NOT NULL, digest TEXT NOT NULL,
                observed REAL NOT NULL, evidence TEXT NOT NULL,
                PRIMARY KEY(identity,url,digest,observed,evidence))''')
            changed = db.execute('INSERT OR IGNORE INTO manufacturer_cards VALUES(?,?,?,?,?)',
                                 (identity,url,digest,observed,json.dumps(observation,ensure_ascii=False,sort_keys=True))).rowcount
        return {'inserted':bool(changed),'sku':target.id,**observation}

    def manufacturer_cards(self, keys, photos, clock):
        if not keys or not photos or not self.path.is_file():
            return {}
        latest = {}
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.1)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manufacturer_cards'").fetchone():
                    return {}
                for start in range(0,len(keys),100):
                    rows = db.execute('''SELECT identity,url,digest,observed,evidence FROM manufacturer_cards
                        WHERE identity IN (SELECT value FROM json_each(?)) AND observed BETWEEN ? AND ?
                        ORDER BY observed DESC''',(json.dumps(keys[start:start+100]), clock-PHOTO_MAX_AGE, clock))
                    for key,url,digest,observed,raw in rows:
                        if (key,url,digest) not in photos or key in latest and latest[key][0]!=observed:
                            continue
                        card = exact_manufacturer_reading(json.loads(raw),clock)
                        if card_observed_time(card['read_at'])==observed:
                            latest.setdefault(key,(observed,[]))[1].append(card | {'photo':photos[key,url,digest]})
        except (OSError,ValueError,TypeError,sqlite3.Error):
            return {}
        return {key:merge_cards(cards) for key,(_,cards) in latest.items()}

    def public_cards(self, identities, clock):
        if not identities or not self.path.is_file():
            return {}
        by_variant = {}
        for identity in identities:
            by_variant.setdefault(catalog_variant(identity),[]).append(identity)
        variants = list(by_variant)
        latest = {}
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro', uri=True,timeout=.1)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='public_cards'").fetchone():
                    return {}
                db.execute('BEGIN')
                for start in range(0,len(variants),100):
                    window = variants[start:start+100]
                    rows = db.execute('''SELECT variant,observed,evidence FROM public_cards
                        WHERE variant IN (SELECT value FROM json_each(?)) AND observed BETWEEN ? AND ?
                        ORDER BY observed DESC''',(json.dumps(window),clock-PHOTO_MAX_AGE,clock))
                    for key, observed, raw in rows:
                        if key in latest and latest[key][0] != observed:
                            continue
                        value = published_reading(json.loads(key)[0],json.loads(raw),clock)
                        if (card_observed_time(value['read_at']) != observed
                                or any(field not in value['values'] for field in NUTRIENTS)):
                            continue
                        latest.setdefault(key,(observed,[]))[1].append(value)
        except (OSError,ValueError,TypeError,sqlite3.Error):
            return {}
        found = {}
        for key, (_, readings) in latest.items():
            evidence = merge_cards(readings)
            for identity in by_variant[key]:
                found[identity] = evidence
        return found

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
                        window = stored_photo_identities(keys[start:start+100])
                        rows = db.execute(f'''SELECT identity,url,digest,pictured,published,recorded_at FROM {table}
                            WHERE identity IN (SELECT value FROM json_each(?))
                            ORDER BY recorded_at DESC''',(json.dumps(list(window)),))
                        for row in rows:
                            stored,url,digest,*_ = row
                            for key in window[stored]:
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

    def variant_readings(self, targets, photo_store, local, cards, clock, *, donors=None):
        """Link reviewed labels to the current branch card and exact gallery file."""
        if not targets or not self.path.is_file():
            return {}
        eligible = {key:current_category_card(cards.get(identity),target)
                    for key,(identity,target) in targets.items()}
        if donors is None:
            branches = {identity for key,(identity,_) in targets.items() if eligible[key]}
            donors = photo_store.photo_donors(sorted(branches),clock)
        allowed, photos = {}, {}
        for key,(identity,target) in targets.items():
            card = eligible[key]
            local_proofs = target.relevant_proofs(local.get(identity,()),card_images=card.get('images'))
            borrowed = matching_nutrition_donors(target,donors.get(identity,()),local_proofs,card)
            links = {}
            for origin,photo in [(identity,photo) for photo in local_proofs] + borrowed:
                signature = (photo['url'],photo['sha256'])
                photos[origin,*signature] = photo
                links.setdefault(origin,set()).add(signature)
            allowed[key] = links
        origins = list(dict.fromkeys(key for key,_,_ in photos))
        labels = self.lookup(origins,photos)
        manufacturers = self.manufacturer_cards(origins,photos,clock)
        public = self.public_cards(list(dict.fromkeys(identity for identity,_ in targets.values())),clock)
        result = {}
        for key,links in allowed.items():
            reviewed, makers = [], []
            for origin, signatures in links.items():
                reviewed.extend(entry for entry in labels.get(origin,())
                                if photo_signature(nutrition_panel(entry)['photo']) in signatures)
                if maker := manufacturers.get(origin):
                    entries = maker['published_cards'] if maker.get('state')=='conflicting' else [maker]
                    makers.extend(entry for entry in entries if photo_signature(entry['photo']) in signatures)
            result[key] = (reviewed,public.get(targets[key][0]),merge_cards(makers))
        return result

    def apply_offers(self, offers):
        targets = {}
        if self.path.is_file():
            for index,offer in enumerate(offers):
                if (target := offer_target(offer)) and (key := target.identity()):
                    targets[index] = (key,target)
        clock = time.time()
        store = LentaPhotos(self.path.parent)
        keys = list(dict.fromkeys(key for key,_ in targets.values()))
        readings = self.variant_readings(targets,store,store.lookup(keys,clock),store.category_cards(keys,clock),clock)
        return [apply_evidence(offer,*readings.get(index,([],None,None))) for index,offer in enumerate(offers)]


def photo_signature(photo):
    return photo['url'],photo['sha256']


def current_category_card(card, target):
    if (card and target.listing_time is not None
            and (card_observed_time(card.get('observed_at')) or 0)>=target.listing_time):
        return card
    return {}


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


def apply_evidence(offer, observations, public=None, manufacturer=None):
    if offer.source != 'lenta' or offer.sales_channel != PICKUP_CHANNEL:
        return offer
    urls = (saved_photo(offer) or {}).get('images',()) if observations or manufacturer else ()
    current = [item for item in observations if nutrition_panel(item)['photo']['url'] in urls]
    manufacturer = selected_manufacturer(manufacturer,urls)
    evidence = merge_public_evidence(select_observation(current),public,manufacturer)
    card = public or manufacturer
    metrics = {key:value for key,value in offer.metrics.items() if key!='nutrition_evidence'}
    nutrition = offer.nutrition
    warnings = [warning for warning in offer.warnings if warning not in (PUBLIC_CARD_WARNING,MANUFACTURER_CARD_WARNING)]
    origin = metrics.get('nutrition_observation')
    if isinstance(origin,dict) and origin.get('scope') in {FIELD_SCOPE,PUBLISHED_SCOPE,PUBLIC_CARD_SCOPE,MANUFACTURER_CARD_SCOPE}:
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
    elif card and nutrition.basis=='unknown' and all(getattr(nutrition,field) is None for field in NUTRIENTS):
        nutrition = Nutrition(**card['values'])
        origin = {'source_url':card['source_url'],'observed_at':card['read_at'],'cache_hit':True}
        if public:
            origin.update(scope=PUBLIC_CARD_SCOPE,archived=public['archived'])
            warning = PUBLIC_CARD_WARNING
        else:
            origin.update(scope=MANUFACTURER_CARD_SCOPE,basis_source_url=card['basis_source_url'],
                          photo_sha256=card['photo']['sha256'])
            warning = MANUFACTURER_CARD_WARNING
        metrics['nutrition_observation'] = origin
        warnings = [item for item in warnings if item!=NUTRITION_MISSING_WARNING] + [warning]
    if metrics == offer.metrics and nutrition == offer.nutrition and warnings == offer.warnings:
        return offer
    return offer.model_copy(update={'metrics':metrics,'nutrition':nutrition,'warnings':warnings})


def merge_public_evidence(independent, public, manufacturer=None):
    if independent and independent['state']=='conflicting':
        return independent
    cards = [card for card in (public,manufacturer) if card]
    if conflict := next((card for card in cards if card.get('state')=='conflicting'),None):
        return conflict
    observations = ([nutrition_panel(independent)] if independent else []) + cards
    combined = merge_cards(observations)
    if combined and combined.get('state')=='conflicting':
        return {**(independent or {}),'state':'conflicting','different_fields':combined['different_fields'],
                'published_cards':cards}
    return independent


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
