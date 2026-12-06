"""Per-pass, per-channel depth. Historical rows never become fresh coverage."""
from collections import Counter, defaultdict
import hashlib,json,sqlite3,time,math
from uuid import UUID
from contextlib import closing
from datetime import datetime, timezone
from .catalog_fields import catalog_field_coverage
from .coverage_signals import observe as observe_signal, tables as signal_tables
from .ozon_card_fields import delivery_field_summary as ozon_delivery_fields
from zoneinfo import ZoneInfo


def observation_day(stamp):
    return datetime.fromtimestamp(stamp, ZoneInfo('Europe/Moscow')).date().isoformat()


def pass_key(source, store_id, channel, query, context=None):
    identity = [source,store_id,channel,query]
    if context is not None:
        identity.append(context)
    return hashlib.sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()


def card_observed_time(value):
    if not isinstance(value,str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z','+00:00'))
        stamp = parsed.timestamp() if parsed.tzinfo is not None else None
        return stamp if stamp is not None and math.isfinite(stamp) else None
    except (ValueError,TypeError,OverflowError,OSError):
        return None


def bristol_category_fields(row, photos):
    from .bristol_photos import category_targets, working_category_photos

    cards = row.get('sku_card_observations', {})
    ids = set(row.get('ids', ()))
    ids_with_cards = ids & cards.keys()
    reported_total = row.get('total') if (row.get('starts_at_zero') and not row.get('total_changed')
                                           and not row.get('duplicate_or_invalid_ids')) else None
    targets = category_targets(row)
    fields = catalog_field_coverage(ids, reported_total=reported_total, price=row.get('sku_prices'),
        exact_name=(sku for sku, card in cards.items() if card.get('package_unit') in ('g','ml','piece')),
        working_photo=working_category_photos(targets, photos))
    fields['published_name'] = {'confirmed':len(ids_with_cards), 'total':len(ids)}
    fields['published_stock_indicator'] = {
        'confirmed':sum('published_stock_indicator_segments' in cards[sku] for sku in ids_with_cards),
        'total':len(ids),
    }
    fields['published_photo_links'] = {
        'confirmed':len(targets),
        'total':len(ids),
    }
    return fields


def amwine_nutrition_record(nutrition, url, checked_at):
    from .deep_catalog import NUTRITION_FIELDS, kbju_complete

    record = {'nutrition_basis':'unknown','nutrition_status':'unconfirmed',
              'nutrition_observed_at':checked_at}
    if not isinstance(nutrition,dict) or nutrition.get('basis') not in ('100g','100ml'):
        return record
    fields = {key:value for key in NUTRITION_FIELDS
              if type(value := nutrition.get(key)) in (int,float) and math.isfinite(value) and value >= 0}
    if not fields:
        return record
    values = fields | {'basis':nutrition['basis'],'evidence':url}
    return record | {'nutrition':values,'nutrition_basis':values['basis'],
                     'nutrition_status':'complete' if kbju_complete(values) else 'partial'}


def amwine_card_fields(row):
    from .deep_catalog import kbju_complete
    from .normalize import assorted_product

    cards = row.get('sku_card_observations', {})
    prices = row.get('sku_prices', {})
    reported_total = row.get('total') if (
        row['scope'] == 'category_then_branch_cards' and row.get('starts_at_zero')
        and not row.get('amwine_unidentified_manifest_rows')
        and not (row.get('amwine_card_slots') or {}).get('rows_without_article')
        and not row.get('total_changed') and not row.get('duplicate_or_invalid_ids')) else None
    photo_urls = Counter(card['photo_candidate'] for card in cards.values() if card.get('photo_candidate'))
    photos = {sku:card['photo'] for sku,card in cards.items() if card.get('photo')}
    digests = Counter(photo['sha256'] for photo in photos.values())
    names = set()
    for sku, card in cards.items():
        name = card.get('name')
        if name is None and (price := prices.get(sku)):
            if (price.get('source') == 'amwine' and price.get('retailer_article') == sku
                    and (price.get('store') or {}).get('id') == card['store_id']
                    and price.get('url') == card['url'] and price.get('observed_at') == card['observed_at']):
                name = price.get('name')
        if isinstance(name, str) and name.strip() and not assorted_product(name):
            names.add(sku)
    nutrition = {sku:label['basis'] for sku,card in cards.items() if sku in names
                 and card.get('nutrition_status')=='complete'
                 and card_observed_time(card.get('nutrition_observed_at')) is not None
                 and kbju_complete(label := card.get('nutrition')) and label.get('evidence')==card.get('url')}
    return catalog_field_coverage(row['ids'], reported_total=reported_total, price=prices, exact_name=names,
        nutrition=nutrition,
        availability=(sku for sku, card in cards.items() if card.get('published_availability') in
                      ('in_stock', 'out_of_stock', 'limited')),
        working_photo=(sku for sku, photo in photos.items() if sku in names and
                       photo_urls[photo['url']] == 1 and digests[photo['sha256']] == 1))


def winelab_card_fields(row):
    from .market import canonical_text
    from .ranking import normalized_address
    from .winelab import exact_title

    cards = row.get('sku_card_observations',{})
    prices = row.get('sku_prices',{})
    store = row['store']
    names, exact = {}, set()
    for sku, card in cards.items():
        name = card.get('name')
        matches_variant = card.get('exact_variant') is True
        if name is None and (price := prices.get(sku)):
            priced_store = price.get('store') or {}
            address = normalized_address(card.get('store_address'))
            if (price.get('source')=='winelab' and price.get('catalog_product_id')==sku
                    and priced_store.get('id')==card.get('store_id')==store['id']
                    and address and normalized_address(priced_store.get('address'))==address
                    and price.get('store_context_verified') is True
                    and price.get('observed_at')==card.get('observed_at')):
                name = price.get('name')
                matches_variant = exact_title(name)
        if isinstance(name,str) and (title := canonical_text(name)):
            names[sku] = title
            if matches_variant:
                exact.add(sku)
    repeated = Counter(names.values())
    exact = {sku for sku in exact if repeated[names[sku]]==1}
    photos = {sku:card['photo'] for sku,card in cards.items() if card.get('photo')}
    image_digests = Counter(photo['sha256'] for photo in photos.values())
    total = row.get('total') if (row.get('starts_at_zero') and not row.get('total_changed')
                                and not row.get('duplicate_or_invalid_ids')) else None
    fields = catalog_field_coverage(row['ids'],reported_total=total,price=prices,exact_name=exact,
        availability=(sku for sku,card in cards.items() if card.get('published_availability') in ('in_stock','out_of_stock')),
        working_photo=(sku for sku,photo in photos.items() if sku in exact and image_digests[photo['sha256']]==1))
    fields['published_name'] = {'confirmed':len(set(row['ids']) & names.keys()),'total':fields['exact_name']['total']}
    fields['published_photo_links'] = {'confirmed':sum(sku in exact and bool(cards[sku].get('photo_candidate'))
                                                      for sku in row['ids']),'total':fields['exact_name']['total']}
    return fields


def retain_winelab_photo(card, earlier, stamp):
    from .product_media import PHOTO_RECHECK_SECONDS, verified_photo, winelab_image_sku

    identity = ('retailer_article','store_id','store_address','name','photo_candidate','exact_variant')
    if (not earlier or card.get('photo') or card.get('exact_variant') is not True
            or any(card.get(field)!=earlier.get(field) for field in identity)):
        return card
    sku, url = card['retailer_article'],card.get('photo_candidate')
    if winelab_image_sku(url)!=sku:
        return card
    if (photo := verified_photo('winelab',earlier.get('photo'))) and photo['url']==url:
        checked = card_observed_time(photo['checked_at'])
        if checked is not None and 0 <= stamp-checked <= PHOTO_RECHECK_SECONDS:
            return card | {'photo':photo}
    attempt = earlier.get('photo_attempt') or {}
    return card | {'photo_attempt':attempt} if attempt.get('retry_after',0)>stamp else card


def fixprice_listing_evidence(passes):
    memberships = Counter()
    exact_variants, declared_variants = {}, {}
    prices, quantities, macros = set(), set(), set()
    age_markers = {}
    for row in passes:
        memberships.update(row['ids'])
        for key in row['ids']:
            product, _, variant = key.partition(':')
            variants = exact_variants.setdefault(product, set())
            if variant:
                variants.add(variant)
        for key, card in row.get('sku_card_observations', {}).items():
            product = key.partition(':')[0]
            count = card.get('declared_variant_count')
            if type(count) is int and count > 0:
                declared_variants.setdefault(product, set()).add(count)
            if card.get('catalog_quantity') is not None:
                quantities.add(key)
            if type(card.get('publisher_age_marker')) is bool:
                age_markers.setdefault(key, set()).add(card['publisher_age_marker'])
        for key, price in row.get('sku_prices', {}).items():
            prices.add(key)
            if price.get('nutrition_observed_at') and all(price['nutrition'].get(field) is not None
                                                          for field in ('kcal','protein','fat','carbs')):
                macros.add(key)

    variant_status = Counter()
    for product, variants in exact_variants.items():
        counts = declared_variants.get(product, set())
        if not counts:
            variant_status['unknown'] += 1
        else:
            expected = next(iter(counts))
            if len(counts) != 1 or len(variants) > expected:
                variant_status['inconsistent'] += 1
            elif len(variants) < expected:
                variant_status['unread'] += 1
            else:
                variant_status['matched'] += 1
    return {
        'rows_across_completed_leaves': sum(memberships.values()),
        'unique_listing_keys': len(memberships),
        'products': len(exact_variants),
        'products_matching_listed_variant_count': variant_status['matched'],
        'products_with_unread_listed_variants': variant_status['unread'],
        'products_with_unknown_variant_count': variant_status['unknown'],
        'products_with_inconsistent_variant_count': variant_status['inconsistent'],
        'keys_with_price': len(prices), 'keys_with_pickup_quantity': len(quantities), 'keys_with_complete_kbju': len(macros),
        'keys_with_age_marker_reported': len(age_markers),
        'keys_marked_age_restricted': sum(markers == {True} for markers in age_markers.values()),
        'keys_with_conflicting_age_markers': sum(len(markers) > 1 for markers in age_markers.values()),
    }


def fixprice_parent_progress(parent, complete_leaves, leaf_count):
    if parent is None:
        return None
    category = parent['published_category']
    keys = set(parent['ids'])
    head_verified = category.get('head_verified') is True
    complete = parent['complete'] and category.get('menu_verified_from_start') is True and head_verified
    compared = complete and leaf_count > 0 and len(complete_leaves) == leaf_count
    evidence = fixprice_listing_evidence([parent])
    evidence['listing_rows'] = evidence.pop('rows_across_completed_leaves')
    result = {
        'scope':'published_food_root', 'category_id':category['category_id'], 'path':category['path'],
        'title':category['title'], 'total':parent['total'], 'unique_products_read':len(keys),
        'started_at':parent['started_at'], 'last_observed_at':parent['last_observed_at'],
        'complete':complete, 'head_verified':head_verified, 'compared_to_all_leaves':compared,
        'root_only_keys':None, 'leaf_only_keys':None, 'overlap_keys':None,
        'listing_evidence':evidence,
    }
    if compared:
        leaf_keys = {sku for row in complete_leaves.values() for sku in row['ids']}
        root_only = keys - leaf_keys
        prices = parent.get('sku_prices', {})
        cards = parent.get('sku_card_observations', {})
        result.update(
            root_only_keys=len(root_only), leaf_only_keys=len(leaf_keys - keys), overlap_keys=len(keys & leaf_keys),
            root_only_examples=[{'key':sku, 'has_price':sku in prices, 'native_category_id':cards.get(sku, {}).get('native_category_id'),
                                 'publisher_age_marker':cards.get(sku, {}).get('publisher_age_marker')}
                                for sku in sorted(root_only)[:40]],
        )
    return result


class CatalogProgress:
    def __init__(self,runtime):
        self.path=runtime/'catalog-progress.sqlite3'
        with closing(sqlite3.connect(self.path)) as db,db:
            signal_tables(db)
            db.execute('CREATE TABLE IF NOT EXISTS passes(key TEXT PRIMARY KEY,data TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS page_receipts(id TEXT PRIMARY KEY, applied REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS catalog_migrations(name TEXT PRIMARY KEY)')
            db.execute('''CREATE TABLE IF NOT EXISTS magnolia_field_observations (
                pass_key TEXT NOT NULL, generation REAL NOT NULL, sku TEXT NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(pass_key, generation, sku))''')
            db.execute('''CREATE TABLE IF NOT EXISTS globus_field_observations (
                pass_key TEXT NOT NULL, generation TEXT NOT NULL, sku TEXT NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(pass_key, generation, sku))''')
            db.execute('CREATE INDEX IF NOT EXISTS globus_field_sku ON globus_field_observations(sku)')
            db.execute('''CREATE TABLE IF NOT EXISTS dixy_address_price_retries (
                store_id TEXT NOT NULL, address TEXT NOT NULL, channel TEXT NOT NULL, sku TEXT NOT NULL,
                observed REAL NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(store_id,address,channel,sku))''')
            db.execute('''CREATE TABLE IF NOT EXISTS dixy_address_card_retries (
                store_id TEXT NOT NULL, address TEXT NOT NULL, channel TEXT NOT NULL, pass_key TEXT NOT NULL,
                pass_observed_at REAL NOT NULL, sku TEXT NOT NULL, observed REAL NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(store_id,address,channel,sku))''')
            db.execute('''CREATE TABLE IF NOT EXISTS perekrestok_category_refreshes (
                pass_key TEXT PRIMARY KEY, snapshot TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS perekrestok_category_archives (
                pass_key TEXT NOT NULL, generation TEXT NOT NULL,
                replaced_at REAL NOT NULL, snapshot TEXT NOT NULL,
                PRIMARY KEY(pass_key,generation))''')
            db.execute('''CREATE INDEX IF NOT EXISTS perekrestok_category_archives_date
                ON perekrestok_category_archives(pass_key,replaced_at)''')
            db.execute('''CREATE TABLE IF NOT EXISTS magnolia_category_refreshes (
                pass_key TEXT NOT NULL, generation TEXT NOT NULL, from_started_at REAL NOT NULL,
                snapshot TEXT, state TEXT NOT NULL,
                PRIMARY KEY(pass_key,generation))''')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS magnolia_pending_refresh
                ON magnolia_category_refreshes(pass_key) WHERE state='pending' ''')
            db.execute('''CREATE TABLE IF NOT EXISTS magnolia_category_archives (
                pass_key TEXT NOT NULL, started_at REAL NOT NULL, replaced_at REAL NOT NULL,
                snapshot TEXT NOT NULL, PRIMARY KEY(pass_key,started_at))''')
            db.execute('''CREATE TABLE IF NOT EXISTS lenta_category_refreshes (
                pass_key TEXT PRIMARY KEY, generation TEXT NOT NULL, snapshot TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS lenta_category_archives (
                pass_key TEXT NOT NULL, started_at REAL NOT NULL, replaced_at REAL NOT NULL,
                snapshot TEXT NOT NULL, PRIMARY KEY(pass_key,started_at))''')
            db.execute('''CREATE TABLE IF NOT EXISTS amwine_photo_audit_receipts (
                job_id TEXT PRIMARY KEY, result TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS dixy_previous_passes (
                pass_key TEXT PRIMARY KEY, address TEXT NOT NULL, observed REAL NOT NULL,
                snapshot TEXT NOT NULL, summary TEXT NOT NULL)''')
        self.path.chmod(0o600)

    def saved_pass(self, source, store_id, channel, query, context=None):
        with closing(sqlite3.connect(self.path)) as db:
            found = db.execute('SELECT data FROM passes WHERE key=?',
                               (pass_key(source,store_id,channel,query,context),)).fetchone()
        return json.loads(found[0]) if found else None

    def saved_magnolia_refresh(self, store_id, query, path, generation=None):
        key = pass_key('magnolia',store_id,'direct',query,path)
        with closing(sqlite3.connect(self.path)) as db:
            found = db.execute('''SELECT snapshot FROM magnolia_category_refreshes
                WHERE pass_key=? AND state='pending' AND (? IS NULL OR generation=?)''',
                (key,generation,generation)).fetchone()
        return json.loads(found[0]) if found else None

    def archived_magnolia_pass(self, store_id, query, path, started_at):
        key = pass_key('magnolia',store_id,'direct',query,path)
        with closing(sqlite3.connect(self.path)) as db:
            found = db.execute('''SELECT snapshot FROM magnolia_category_archives
                WHERE pass_key=? AND started_at=?''',(key,started_at)).fetchone()
        return json.loads(found[0]) if found else None

    def branch_field_audit_receipt(self, job_id):
        if not job_id:
            return None
        # Keep the existing table so in-flight Amwine audits can still recover.
        with closing(sqlite3.connect(self.path)) as db:
            found = db.execute('SELECT result FROM amwine_photo_audit_receipts WHERE job_id=?', (job_id,)).fetchone()
        return json.loads(found[0]) if found else None

    def save_branch_card_fields(self, target, selected, outcomes, result, job_id, *, mode):
        from .product_media import image_url, verified_photo

        source = target['source']
        if source != 'amwine' and (source != 'winelab' or mode != 'verify_photo'):
            raise ValueError('unsupported_branch_field_scope')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if job_id and (receipt := db.execute('SELECT result FROM amwine_photo_audit_receipts WHERE job_id=?',
                                                 (job_id,)).fetchone()):
                return json.loads(receipt[0])
            row = db.execute('SELECT data FROM passes WHERE key=?', (target['key'],)).fetchone()
            if not row:
                return None
            saved = json.loads(row[0])
            cards = saved.get('sku_card_observations', {})
            if (any(saved.get(key) != target.get(key) for key in ('store','day','started_at','last_observed_at',
                                                                 'last_attempt_at','next_offset','ids','scope'))
                    or any(cards.get(sku) != selected[sku] for sku in outcomes)):
                return None

            urls = Counter(card['photo_candidate'] for card in cards.values() if card.get('photo_candidate'))
            observations, written, recovered, labels = {}, 0, 0, Counter()
            attempt_key = {'nutrition':'nutrition_attempt','recover_photo':'photo_candidate_attempt',
                           'verify_photo':'photo_attempt'}[mode]
            for sku, outcome in outcomes.items():
                card = cards[sku]
                if mode == 'nutrition':
                    if outcome['state'] in {'complete','partial','unconfirmed'}:
                        nutrition = amwine_nutrition_record(outcome.get('nutrition'),card['url'],outcome['checked_at'])
                        if 'nutrition' in nutrition or not card.get('nutrition'):
                            card.update(nutrition)
                        labels[nutrition['nutrition_status']] += 1
                elif mode == 'recover_photo':
                    if url := image_url('amwine',outcome.get('candidate_url')):
                        card['photo_candidate'] = url
                        recovered += 1
                else:
                    url = card['photo_candidate']
                    if urls[url] != 1:
                        continue
                    photo = verified_photo(source, outcome)
                    if photo and photo['url'] == url:
                        card['photo'] = photo
                        written += 1
                card[attempt_key] = {key:outcome[key] for key in ('state','checked_at','retry_after')}
                observations[sku] = outcome['state']
            audit = result['field_audit'] | {
                'attempted': len(observations), 'photos_written': written, 'outcomes': observations,
            }
            if mode == 'recover_photo':
                audit['candidates_written'] = recovered
            elif mode == 'nutrition':
                audit['nutrition_complete'] = labels['complete']
                audit['nutrition_partial'] = labels['partial']
            summarize = amwine_card_fields if source=='amwine' else winelab_card_fields
            result = result | {'field_audit':audit,'field_coverage':summarize(saved)}
            if observations:
                db.execute('UPDATE passes SET data=? WHERE key=?', (json.dumps(saved,ensure_ascii=False),target['key']))
            if job_id:
                db.execute('INSERT INTO amwine_photo_audit_receipts VALUES (?,?)',
                           (job_id, json.dumps(result,ensure_ascii=False)))
            return result

    def saved_boundary(self, source, store, channel, query, offset):
        from .ranking import normalized_address
        from .normalize import distance

        if (state := self.saved_pass(source,store['id'],channel,query)) is None:
            return None
        old = state['store']
        if (state['day']!=observation_day(time.time()) or state.get('next_offset')!=offset
                or normalized_address(old.get('address'))!=normalized_address(store.get('address'))):
            return None
        coordinates = [point.get(key) for point in (old,store) for key in ('latitude','longitude')]
        if None in coordinates or distance(*coordinates) > 30:
            return None
        return state

    def _archive_dixy_pass(self, db, row, replaced_at):
        from .dixy_progress import addressed_pass, pass_field_coverage
        from .ranking import normalized_address

        observed_at = row.get('last_observed_at')
        if (not addressed_pass(row) or row.get('accounting_version') != 2 or not row.get('ids')
                or not observed_at or observed_at > replaced_at):
            return
        address = normalized_address(row['store'].get('address'))
        if not address:
            return
        fields = pass_field_coverage(self.path.parent,[row],replaced_at)[row['key']]
        summary = {'observed_at':observed_at,'replaced_at':replaced_at,'historical':True,
                   'index_candidates_read':len(row['ids']),'search_index_total':row.get('total'),
                   'catalog_field_coverage':fields,'full_assortment_verified':False}
        db.execute('''INSERT INTO dixy_previous_passes VALUES (?,?,?,?,?)
            ON CONFLICT(pass_key) DO UPDATE SET address=excluded.address, observed=excluded.observed,
                snapshot=excluded.snapshot, summary=excluded.summary
            WHERE excluded.observed > dixy_previous_passes.observed''',
            (row['key'],address,observed_at,json.dumps(row,ensure_ascii=False),json.dumps(summary,ensure_ascii=False)))

    def archived_perekrestok_pass(self, store_id, sap, category_id, generation):
        key = pass_key('perekrestok', store_id, 'direct', '', ('selected_store_category_feed', sap, category_id))
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT snapshot FROM perekrestok_category_archives WHERE pass_key=? AND generation=?',
                             (key, generation)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _perekrestok_archive(db, row, replaced_at):
        from .perekrestok_progress import refresh_anchor

        anchor = refresh_anchor(row.get('published_category') or {})
        if anchor and row['end_reached'] and row['starts_at_zero'] and not row.get('duplicate_or_invalid_ids'):
            db.execute('INSERT OR IGNORE INTO perekrestok_category_archives VALUES (?,?,?,?)',
                       (row['key'], anchor, replaced_at, json.dumps(row,ensure_ascii=False)))

    def record(self,source,store,channel,query,ids,*,offset=0,next_offset=None,total=None,
               complete=False,error=None,elapsed=None,pages_read=1,observed_at=None,scope=None,batch_id=None,
               page_gaps=None,sku_categories=None,sku_prices=None,sku_price_gaps=None,pass_context=None,
               sku_card_observations=None,published_category=None,variant_anchors=None,perekrestok_refresh_from=None,
               amwine_listing_slots=None,amwine_card_slots=None,amwine_unidentified_manifest_rows=None,
               magnolia_refresh=None,lenta_refresh=None):
        from .ranking import normalized_address
        from .edadeal import PUBLISHED_WINDOW_LIMIT
        raw_ids=list(ids)
        ids={str(i) for i in raw_ids if i not in (None,'','None')}
        stamp=time.time() if observed_at is None else observed_at
        day=observation_day(stamp)
        starts_at_zero=offset in (0,[0,0])
        scope=scope or ('published_promotions' if channel=='edadeal' else 'search_results' if query else 'published_catalog')
        ozon_delivery = source=='ozon_fresh' and channel=='delivery_catalog' and scope=='delivery_search'
        if ozon_delivery:
            total = None
        if lenta_refresh is not None:
            prior_start = lenta_refresh.get('from_started_at') if isinstance(lenta_refresh,dict) else None
            generation = lenta_refresh.get('generation') if isinstance(lenta_refresh,dict) else None
            try:
                valid_generation = isinstance(generation,str) and UUID(hex=generation).version==4 and UUID(hex=generation).hex==generation
            except ValueError:
                valid_generation = False
            if (not valid_generation or type(prior_start) not in (int,float) or not math.isfinite(prior_start)
                    or prior_start<=0 or magnolia_refresh is not None or perekrestok_refresh_from is not None
                    or type(pages_read) is not int or pages_read<1):
                raise ValueError('lenta_category_refresh_unverified')
        if magnolia_refresh is not None:
            try:
                generation = magnolia_refresh['generation']
                valid_generation = isinstance(generation,str) and UUID(hex=generation).version == 4 and UUID(hex=generation).hex == generation
                prior_start = magnolia_refresh['from_started_at']
                valid_start = type(prior_start) in (float,int) and math.isfinite(prior_start) and prior_start > 0
            except (KeyError,TypeError,ValueError,AttributeError):
                valid_generation = valid_start = False
            if (not valid_generation or not valid_start or source!='magnolia' or channel!='direct'
                    or scope!='published_product_category' or perekrestok_refresh_from is not None
                    or type(pages_read) is not int or pages_read < 0
                    or total is not None and (type(total) is not int or total < 0)
                    or not isinstance(published_category,dict) or pass_context != published_category.get('path')):
                raise ValueError('magnolia_refresh_unverified')
            magnolia_refresh = {'from_started_at':float(prior_start),'generation':generation}
        slot_key = None
        if amwine_listing_slots is not None or amwine_card_slots is not None:
            listing = amwine_listing_slots is not None
            slots = amwine_listing_slots if listing else amwine_card_slots
            slot_key = 'amwine_listing_slots' if listing else 'amwine_card_slots'
            if (source!='amwine' or channel!='direct' or scope != (
                    'published_product_category' if listing else 'category_then_branch_cards')
                    or listing and amwine_card_slots is not None
                    or not isinstance(slots,dict) or set(slots)!={'rows_read','rows_without_article','reported_rows'}
                    or any(type(value) is not int for value in slots.values())
                    or not 0 <= slots['rows_without_article'] <= slots['rows_read'] <= slots['reported_rows']
                    or type(total) is not int or slots['reported_rows'] != total
                    or type(offset) is not int or not 0 <= offset <= slots['rows_read']
                    or (next_offset is None and slots['rows_read'] != total)
                    or (next_offset is not None and (type(next_offset) is not int or slots['rows_read'] != next_offset))):
                raise ValueError('amwine_slot_progress_unverified')
        if amwine_unidentified_manifest_rows is not None and (
                slot_key!='amwine_card_slots' or type(amwine_unidentified_manifest_rows) is not int
                or not slots['rows_without_article'] <= amwine_unidentified_manifest_rows
                <= slots['reported_rows'] - slots['rows_read'] + slots['rows_without_article']):
            raise ValueError('amwine_slot_progress_unverified')
        k=pass_key(source,store['id'],channel,query,pass_context)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE');found=db.execute('SELECT data FROM passes WHERE key=?',(k,)).fetchone()
            old=json.loads(found[0]) if found else {}
            if batch_id:
                applied=db.execute('INSERT OR IGNORE INTO page_receipts VALUES(?,?)',(batch_id,time.time()))
                if not applied.rowcount:
                    return old
            if old.get('last_attempt_at',0)>stamp:
                return old
            previous_live = None
            previous_magnolia = None
            previous_lenta = None
            if lenta_refresh is not None:
                from .deep_catalog import branch_matches
                from .lenta import PICKUP_CHANNEL
                from .lenta_catalog import SCOPE, same_section

                previous_lenta = old
                generation = lenta_refresh['generation']
                category = published_category or {}
                category_id = category.get('category_id')
                if (source!='lenta' or channel!=PICKUP_CHANNEL or scope!=SCOPE or not old.get('complete')
                        or old['started_at'] != lenta_refresh['from_started_at']
                        or not branch_matches(old['store'],store) or stamp <= old['last_attempt_at']
                        or type(category_id) is not int or str(category_id)!=pass_context
                        or category_id!=old.get('published_category',{}).get('category_id')):
                    return old
                pending = db.execute('SELECT generation,snapshot FROM lenta_category_refreshes WHERE pass_key=?',
                                     (k,)).fetchone()
                old = {}
                if pending:
                    staged = json.loads(pending[1])
                    if stamp <= staged['last_attempt_at']:
                        return previous_lenta
                    if pending[0]==generation:
                        if starts_at_zero:
                            return previous_lenta
                        old = staged
                if not starts_at_zero and (not old or old['next_offset']!=offset or old['day']!=day
                        or old['published_category'].get('menu_sha256')!=category.get('menu_sha256')
                        or not same_section(old['published_category'],category)):
                    return previous_lenta
            if magnolia_refresh is not None:
                from .deep_catalog import branch_matches

                previous_magnolia = old
                previous_category = old.get('published_category') or {}
                if (old.get('source')!='magnolia' or old.get('channel')!='direct'
                        or old.get('scope')!='published_product_category'
                        or old.get('started_at') != magnolia_refresh['from_started_at']
                        or not old.get('end_reached') or not old.get('starts_at_zero')
                        or old.get('duplicate_or_invalid_ids') or old.get('total_changed') or old.get('page_gaps')
                        or old.get('total') is not None and old['total'] != len(old.get('ids',()))
                        or not branch_matches(old.get('store'),store) or stamp <= old['last_attempt_at']
                        or not previous_category.get('path') or not previous_category.get('path_titles')
                        or any(previous_category.get(key)!=published_category.get(key) for key in ('path','title','path_titles'))
                        or previous_category.get('native_category_id') is not None
                           and published_category.get('native_category_id') is not None
                           and previous_category['native_category_id'] != published_category['native_category_id']):
                    return old
                known = db.execute('''SELECT state FROM magnolia_category_refreshes
                    WHERE pass_key=? AND generation=?''',(k,generation)).fetchone()
                if known and known[0]!='pending':
                    return previous_magnolia
                pending = db.execute('''SELECT generation,snapshot FROM magnolia_category_refreshes
                    WHERE pass_key=? AND state='pending' ''',(k,)).fetchone()
                old = json.loads(pending[1]) if pending else {}
                if old and stamp <= old.get('last_attempt_at',0):
                    return previous_magnolia
                if pending and pending[0]!=generation:
                    if not starts_at_zero:
                        return previous_magnolia
                    old = {}
                elif not starts_at_zero:
                    if not old or old.get('next_offset')!=offset or old.get('day')!=day:
                        return previous_magnolia
                    staged_category = old.get('published_category') or {}
                    if (staged_category.get('native_category_id') is not None
                            and staged_category.get('native_category_id') != published_category.get('native_category_id')):
                        return previous_magnolia
                elif old.get('pages',0) and pages_read:
                    # A replayed opening window is not an explicit generation reset.
                    return previous_magnolia
                if pages_read==0 and (not starts_at_zero or raw_ids or complete):
                    return previous_magnolia
            if perekrestok_refresh_from:
                from .deep_catalog import branch_matches
                from .perekrestok_progress import refresh_anchor

                previous_live = old
                generation = (published_category or {}).get('generation')
                previous_anchor = refresh_anchor(old.get('published_category') or {})
                if (source != 'perekrestok' or channel != 'direct' or scope != 'selected_store_category_feed'
                        or not generation or generation == perekrestok_refresh_from
                        or previous_anchor != perekrestok_refresh_from
                        or not old.get('end_reached') or not old.get('starts_at_zero')
                        or old.get('duplicate_or_invalid_ids') or not branch_matches(old['store'],store)
                        or stamp <= old['last_attempt_at']):
                    return old
                staged = db.execute('SELECT snapshot FROM perekrestok_category_refreshes WHERE pass_key=?',(k,)).fetchone()
                old = json.loads(staged[0]) if staged else {}
                if old.get('last_attempt_at',0) >= stamp:
                    return old
                if not starts_at_zero and ((old.get('published_category') or {}).get('generation') != generation
                                           or old.get('next_offset') != offset or old.get('day') != day):
                    return previous_live
            if (source=='perekrestok' and scope=='selected_store_category_feed'
                    and old.get('last_attempt_at')==stamp
                    and (old.get('published_category') or {}).get('report_fingerprint')
                        != (published_category or {}).get('report_fingerprint')):
                raise ValueError('category_progress_conflicting_observation')
            context_changed=old and normalized_address(store.get('address'))!=normalized_address(old['store'].get('address'))
            previous_category = old.get('published_category') or {}
            previous_menu = previous_category.get('menu') or {}
            menu = (published_category or {}).get('menu') or {}
            menu_changed = bool(previous_menu and previous_menu['fingerprint'] != menu.get('fingerprint'))
            if source == 'bristol' and old and published_category is not None:
                previous_bristol_menu = previous_category.get('bristol_food_menu') or {}
                bristol_menu = published_category.get('bristol_food_menu') or {}
                menu_changed = (previous_bristol_menu.get('fingerprint') != bristol_menu.get('fingerprint'))
            same_globus_generation = (source == 'globus' and previous_category.get('generation')
                and previous_category['generation'] == (published_category or {}).get('generation'))
            reset=(not old or (old['day']!=day and not same_globus_generation) or starts_at_zero or context_changed
                   or menu_changed or old.get('scope')!=scope or old.get('accounting_version')!=2)
            if source=='dixy' and reset and old and not context_changed and old.get('scope')==scope:
                self._archive_dixy_pass(db,old,stamp)
            r={'key':k,'source':source,'store':store,'channel':channel,'query':query,'day':day,'started_at':stamp,
               'ids':[],'pages':0,'starts_at_zero':starts_at_zero,'total':total,'scope':scope,'accounting_version':2,
               'last_complete_at':old.get('last_complete_at') if not (context_changed or menu_changed)
               and old.get('accounting_version')==2 else None} if reset else old
            if published_category is not None:
                r['published_category'] = dict(published_category)
                if source == 'fixprice':
                    # Legacy prefixes can finish reading a category without certifying a menu-wide pass.
                    verified = bool(menu and (starts_at_zero and pages_read > 0
                                              or not reset and previous_category.get('menu_verified_from_start')))
                    r['published_category']['menu_verified_from_start'] = verified
            if magnolia_refresh is not None:
                r['magnolia_refresh'] = magnolia_refresh
                if not reset and pages_read and total != old.get('total'):
                    r['total_changed'] = True
            if not reset and offset != r.get('next_offset'):r['starts_at_zero']=False
            if total is not None and r.get('total') not in (None,total):r['total_changed']=True
            r['total']=total if total is not None or ozon_delivery else r.get('total')
            prior=set(r['ids'])
            if prior & ids or len(raw_ids)!=len(ids):
                r['duplicate_or_invalid_ids']=True
            r['ids']=sorted(prior|ids)
            if slot_key is not None:
                previous_slots = old.get(slot_key) if not reset else None
                if (previous_slots and (slots['rows_read'] < previous_slots['rows_read']
                                       or slots['rows_without_article'] < previous_slots['rows_without_article'])
                        or r['starts_at_zero'] and len(r['ids']) != slots['rows_read']-slots['rows_without_article']):
                    raise ValueError('amwine_slot_progress_unverified')
                r[slot_key] = slots
                if amwine_unidentified_manifest_rows is not None:
                    r['amwine_unidentified_manifest_rows'] = amwine_unidentified_manifest_rows
            if sku_categories is not None:
                memberships = r.setdefault('sku_categories', {})
                for sku in ids & sku_categories.keys():
                    memberships[sku] = sorted(set(memberships.get(sku, ())) | set(sku_categories[sku]))
            if sku_prices is not None:
                saved_prices = r.setdefault('sku_prices', {})
                saved_prices.update({sku:sku_prices[sku] for sku in ids & sku_prices.keys()})
            if variant_anchors:
                variants = r.setdefault('variant_anchors', {})
                variants.update({sku:anchor for sku,anchor in variant_anchors.items() if sku in ids})
            if sku_card_observations is not None:
                saved_cards = r.setdefault('sku_card_observations', {})
                prior_cards = old.get('sku_card_observations', {})
                for sku in ids & sku_card_observations.keys():
                    card = sku_card_observations[sku]
                    observed = card_observed_time(card.get('observed_at'))
                    earlier = prior_cards.get(sku)
                    previous = card_observed_time((earlier or {}).get('observed_at'))
                    if source=='winelab' and channel=='direct' and scope=='search_results':
                        card = retain_winelab_photo(card,earlier,stamp)
                    if (observed is not None and 0 <= stamp-observed <= 300
                            and (previous is None or observed > previous or observed == previous and card == earlier)):
                        saved_cards[sku] = card
            if sku_price_gaps is not None:
                saved_gaps = r.setdefault('sku_price_gaps', {})
                for sku in ids:
                    if sku in sku_price_gaps:
                        saved_gaps[sku] = sku_price_gaps[sku]
                    else:
                        saved_gaps.pop(sku,None)
            r['pages']+=pages_read
            if page_gaps:
                gaps = {page['offset']: page for page in r.get('page_gaps', [])}
                gaps.update({page['offset']: page for page in page_gaps})
                r['page_gaps'] = sorted(gaps.values(), key=lambda page: page['offset'])
            r.update(last_attempt_at=stamp,next_offset=next_offset,error=error,retry_after=stamp+900 if error else 0)
            if pages_read:r['last_observed_at']=stamp
            if elapsed and ids:r['seconds_per_row']=elapsed/len(ids)
            r['end_reached']=bool(complete and next_offset is None and not error)
            capped=channel=='edadeal' and (r['total'] or 0)>=PUBLISHED_WINDOW_LIMIT
            slot_progress = r.get('amwine_listing_slots') or r.get('amwine_card_slots')
            unidentified_slots = bool(r.get('amwine_unidentified_manifest_rows')
                                      or slot_progress and slot_progress['rows_without_article'])
            r['complete']=bool(r['end_reached'] and r['starts_at_zero'] and not r.get('total_changed')
                and not r.get('duplicate_or_invalid_ids') and not capped and not unidentified_slots and r['total']==len(r['ids']))
            if previous_magnolia is not None:
                r['complete'] = bool(r['complete'] and not r.get('page_gaps') and r['pages'] > 0)
            if previous_lenta is not None:
                r['complete'] = bool(r['complete'] and r['published_category'].get('head_verified') is True
                                     and not r.get('page_gaps'))
            if r['complete']:r['last_complete_at']=stamp
            if previous_lenta is not None:
                if not r['complete']:
                    db.execute('INSERT OR REPLACE INTO lenta_category_refreshes VALUES(?,?,?)',
                               (k,generation,json.dumps(r,ensure_ascii=False)))
                    return r
                db.execute('INSERT OR IGNORE INTO lenta_category_archives VALUES(?,?,?,?)',
                           (k,previous_lenta['started_at'],stamp,json.dumps(previous_lenta,ensure_ascii=False)))
                db.execute('DELETE FROM lenta_category_refreshes WHERE pass_key=?',(k,))
            if previous_magnolia is not None:
                db.execute('''UPDATE magnolia_category_refreshes SET state='superseded',snapshot=NULL
                    WHERE pass_key=? AND state='pending' AND generation<>?''',(k,generation))
                db.execute('''INSERT INTO magnolia_category_refreshes
                    VALUES(?,?,?,?,?) ON CONFLICT(pass_key,generation) DO UPDATE SET
                    snapshot=excluded.snapshot,state=excluded.state''',
                    (k,generation,magnolia_refresh['from_started_at'],
                     None if r['complete'] else json.dumps(r,ensure_ascii=False),'published' if r['complete'] else 'pending'))
                if not r['complete']:
                    return r
                db.execute('INSERT OR IGNORE INTO magnolia_category_archives VALUES(?,?,?,?)',
                    (k,previous_magnolia['started_at'],stamp,json.dumps(previous_magnolia,ensure_ascii=False)))
            if previous_live is not None:
                if not (r['end_reached'] and r['starts_at_zero'] and not r.get('duplicate_or_invalid_ids')):
                    db.execute('INSERT OR REPLACE INTO perekrestok_category_refreshes VALUES (?,?)',
                               (k,json.dumps(r,ensure_ascii=False)))
                    return r
                self._perekrestok_archive(db,previous_live,stamp)
                db.execute('DELETE FROM perekrestok_category_refreshes WHERE pass_key=?',(k,))
            if (r['end_reached'] and r['starts_at_zero'] and not capped and not unidentified_slots
                    and not r.get('total_changed') and not r.get('duplicate_or_invalid_ids')):
                observe_signal(db, source=source, store_id=store['id'], channel=channel, scope=scope,
                    series=k + ':' + normalized_address(store.get('address')), observed_at=datetime.fromtimestamp(stamp,timezone.utc).isoformat(), count=len(r['ids']))
            db.execute('INSERT OR REPLACE INTO passes VALUES(?,?)',(k,json.dumps(r,ensure_ascii=False)))
        return r

    def missing_price_evidence(self, source, store, channel, query, pass_observed_at):
        key = pass_key(source,store['id'],channel,query)
        with closing(sqlite3.connect(self.path)) as db:
            found = db.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
        if not found:
            return set()
        row = json.loads(found[0])
        if row.get('complete') and self._same_price_pass(row,store,pass_observed_at):
            return set(row['ids']) - row.get('sku_prices',{}).keys()
        return set()

    @staticmethod
    def _same_price_pass(row, store, pass_observed_at):
        from .ranking import normalized_address

        return (row.get('last_attempt_at')==pass_observed_at
                and normalized_address(row['store'].get('address'))==normalized_address(store.get('address')))

    def record_price_evidence(self, source, store, channel, query, pass_observed_at, sku_prices, *, batch_id,
                              sku_card_observations=None, sku_card_index_names=None, sku_card_price_gaps=None):
        from .dixy import same_address
        from .dixy_field_store import product_key
        from .market import canonical_text
        from .offer_state import evidence_age
        from .ranking import normalized_address

        key = pass_key(source,store['id'],channel,query)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
            row = json.loads(found[0]) if found else None
            same_pass = row is not None and self._same_price_pass(row,store,pass_observed_at)
            route = {'dixy_http_store':('direct','dixy_http_address_card'),
                     'dixy_web_store':('dixy_web_store','native_store_directory_and_product_address')}.get(channel)
            address = normalized_address(store.get('address'))
            archive = source == 'dixy' and route and address
            if not same_pass and not archive:
                return
            applied = db.execute('INSERT OR IGNORE INTO page_receipts VALUES(?,?)',(batch_id,time.time()))
            if not applied.rowcount:
                return
            clock = datetime.now(timezone.utc)
            if archive:
                for sku, price in sku_prices.items():
                    observed = card_observed_time(price.get('observed_at'))
                    amount = price.get('price_rub')
                    proof = (price.get('sales_channel'),price.get('price_context_method'))
                    if (proof != route or observed is None or observed > clock.timestamp() or type(amount) not in (int,float)
                            or not math.isfinite(amount) or amount <= 0):
                        continue
                    db.execute('''INSERT INTO dixy_address_price_retries VALUES(?,?,?,?,?,?)
                        ON CONFLICT(store_id,address,channel,sku) DO UPDATE SET
                            observed=excluded.observed,data=excluded.data
                        WHERE excluded.observed > dixy_address_price_retries.observed''',
                        (store['id'],address,channel,sku,observed,json.dumps(price,ensure_ascii=False)))
            if archive and sku_card_observations:
                indexed = set(row['ids']) if same_pass else set()
                for sku, card in sku_card_observations.items():
                    observed = card_observed_time(card.get('observed_at'))
                    variant = product_key(sku,card.get('product_id'),card.get('exact_name'),card.get('url'))
                    if (not variant or observed is None or observed > clock.timestamp() or card.get('sku') != sku
                            or card.get('store_id') != store['id']
                            or not same_address(card.get('store_address'),store.get('address'))):
                        continue
                    db.execute('''INSERT INTO dixy_address_card_retries VALUES(?,?,?,?,?,?,?,?)
                        ON CONFLICT(store_id,address,channel,sku) DO UPDATE SET
                            pass_key=excluded.pass_key,pass_observed_at=excluded.pass_observed_at,
                            observed=excluded.observed,data=excluded.data
                        WHERE excluded.observed > dixy_address_card_retries.observed''',
                        (store['id'],address,channel,key,pass_observed_at,sku,observed,json.dumps(card,ensure_ascii=False)))
                    if sku not in indexed:
                        continue
                    earlier = row.get('sku_card_observations',{}).get(sku,{})
                    price = row.get('sku_prices',{}).get(sku,{})
                    earlier_variant = product_key(sku,earlier.get('product_id'),earlier.get('exact_name'),earlier.get('url'))
                    price_variant = product_key(sku,price.get('catalog_product_id') or price.get('id'),
                                                price.get('name'),price.get('url'))
                    known = {value for value in (earlier_variant,price_variant) if value}
                    index_name = (sku_card_index_names or {}).get(sku)
                    original_variant = (known == {variant} if known
                                        else bool(index_name and canonical_text(index_name) == variant[2]))
                    previous = card_observed_time(earlier.get('observed_at'))
                    if original_variant and (previous is None or previous < observed):
                        row.setdefault('sku_card_observations',{})[sku] = card
                        if not price and (gap := (sku_card_price_gaps or {}).get(sku)):
                            row.setdefault('sku_price_gaps',{})[sku] = gap
            if not same_pass:
                return
            if sku_prices:
                prices = row.setdefault('sku_prices', {})
                for sku in set(row['ids']) & sku_prices.keys():
                    current_age = evidence_age(sku_prices[sku].get('observed_at'),as_of=clock)
                    previous_age = evidence_age((prices.get(sku) or {}).get('observed_at'),as_of=clock)
                    if current_age is not None and current_age>=0 and (previous_age is None or current_age<previous_age):
                        prices[sku] = sku_prices[sku]
                        row.get('sku_price_gaps',{}).pop(sku,None)
            db.execute('UPDATE passes SET data=? WHERE key=?',(json.dumps(row,ensure_ascii=False),key))

    def dixy_price_retries(self, store_id):
        with closing(sqlite3.connect(self.path)) as db:
            observations = db.execute('''SELECT channel,address,COUNT(*),MAX(observed)
                FROM dixy_address_price_retries WHERE store_id=? GROUP BY channel,address''',(store_id,)).fetchall()
        return [{'channel':channel,'address':address,'confirmed_articles':count,
                 'last_price_at':datetime.fromtimestamp(last,timezone.utc).isoformat()}
                for channel,address,count,last in observations]

    def dixy_card_retries(self, store_id):
        with closing(sqlite3.connect(self.path)) as db:
            observations = db.execute('''SELECT channel,address,COUNT(*),MAX(observed)
                FROM dixy_address_card_retries WHERE store_id=? GROUP BY channel,address''',(store_id,)).fetchall()
        return [{'channel':channel,'address':address,'observed_articles':count,
                 'last_card_at':datetime.fromtimestamp(last,timezone.utc).isoformat()}
                for channel,address,count,last in observations]

    def dixy_branch_coverage(self, store_id):
        from .dixy_progress import ANCHOR_SCOPE, branch_field_coverage

        with closing(sqlite3.connect(self.path)) as db:
            rows = [json.loads(data) for data, in db.execute('''SELECT data FROM passes
                WHERE json_extract(data,'$.source')='dixy' AND json_extract(data,'$.scope')=?
                  AND json_extract(data,'$.store.id')=?''',(ANCHOR_SCOPE,store_id))]
        return branch_field_coverage(self.path.parent,rows,time.time())

    def recover_dixy_card_categories(self, load_batches):
        """Restore category IDs only from the same accepted observations in the older outbox."""
        from .dixy import card_category, same_address
        from .dixy_field_store import product_key
        from .dixy_progress import PRICE_CONTEXT, addressed_pass

        marker = 'dixy_card_categories_v1'
        with closing(sqlite3.connect(self.path)) as db,db:
            if db.execute('SELECT 1 FROM catalog_migrations WHERE name=?',(marker,)).fetchone():
                return True
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM catalog_migrations WHERE name=?',(marker,)).fetchone():
                return True
            batches = load_batches()
            if any(not applied for _,_,applied in batches):
                return False
            now = time.time()
            rows, categories = {}, defaultdict(set)
            for batch_id, raw, _ in batches:
                depth = json.loads(raw)
                channel, store = depth['channel'], depth['store']
                if channel not in PRICE_CONTEXT or not db.execute(
                        'SELECT 1 FROM page_receipts WHERE id=?',(batch_id,)).fetchone():
                    continue
                key = pass_key('dixy',store['id'],channel,depth['query'])
                if key not in rows:
                    found = db.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
                    rows[key] = json.loads(found[0]) if found else None
                row = rows[key]
                if not row or not addressed_pass(row) or not same_address(row['store'].get('address'),store.get('address')):
                    continue
                if any(store.get(field) is None or store[field]!=row['store'].get(field)
                       for field in ('latitude','longitude')):
                    continue
                cards = row.get('sku_card_observations',{})
                for sku in set(depth['ids']) & set(row['ids']) & depth['sku_categories'].keys() & cards.keys():
                    card = depth['sku_card_observations'].get(sku)
                    values = depth['sku_categories'][sku]
                    if not card or 'category_id' in card or card != cards[sku] or not isinstance(values,list):
                        continue
                    stamp = card_observed_time(card.get('observed_at'))
                    if (stamp is None or stamp > now or not 0 <= depth['observed_at']-stamp <= 300
                            or card.get('sku') != sku or card.get('store_id') != store['id']
                            or not same_address(card.get('store_address'),store.get('address'))
                            or not product_key(sku,card.get('product_id'),card.get('exact_name'),card.get('url'))):
                        continue
                    categories[key,sku].update(card_category({'section_id':value}) for value in values)
            changed = set()
            for (key,sku), ids in categories.items():
                if len(ids) == 1 and None not in ids:
                    rows[key]['sku_card_observations'][sku]['category_id'] = next(iter(ids))
                    changed.add(key)
            db.executemany('UPDATE passes SET data=? WHERE key=?',[(json.dumps(rows[key],ensure_ascii=False),key) for key in changed])
            db.execute('INSERT INTO catalog_migrations VALUES(?)',(marker,))
        return True

    def saved_magnolia_category(self, store_id, query, path):
        key = pass_key('magnolia',store_id,'direct',query,path)
        with closing(sqlite3.connect(self.path)) as db:
            found = db.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
            if not found:
                return None
            row = json.loads(found[0])
            row['sku_fields'] = {sku:json.loads(data) for sku,data in db.execute('''
                SELECT sku,data FROM magnolia_field_observations WHERE pass_key=? AND generation=?
            ''',(key,row['started_at']))}
            return row

    def magnolia_field_index(self, store_id, read_at):
        from .magnolia_field_store import category_field_index

        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN')
            parameters = (store_id,)
            rows = db.execute('''SELECT data FROM passes
                WHERE json_extract(data,'$.source')='magnolia' AND json_extract(data,'$.store.id')=?
            ''',parameters).fetchall()
            fields = {}
            for key, sku, proof in db.execute('''
                SELECT p.key,f.sku,f.data FROM passes p
                JOIN magnolia_field_observations f ON f.pass_key=p.key
                AND f.generation=json_extract(p.data,'$.started_at')
                WHERE json_extract(p.data,'$.source')='magnolia'
                AND json_extract(p.data,'$.store.id')=?
            ''',parameters):
                fields.setdefault(key,{})[sku] = json.loads(proof)
        return category_field_index((json.loads(data) for data, in rows),fields,read_at)

    def record_magnolia_fields(self, target, sku, anchor, fields):
        from .magnolia_fields import field_anchors

        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT data FROM passes WHERE key=?',(target['key'],)).fetchone()
            if not found:
                return False
            row = json.loads(found[0])
            if (row['started_at'] != target['started_at'] or row['store'] != target['store']
                    or row.get('published_category') != target.get('published_category')
                    or field_anchors(row).get(sku) != anchor):
                return False
            identity = (target['key'],target['started_at'],sku)
            saved = db.execute('''SELECT data FROM magnolia_field_observations
                WHERE pass_key=? AND generation=? AND sku=?''',identity).fetchone()
            if (json.loads(saved[0]) if saved else None) != target.get('sku_fields',{}).get(sku):
                return False
            db.execute('INSERT OR REPLACE INTO magnolia_field_observations VALUES(?,?,?,?)',
                       (*identity,json.dumps(fields,ensure_ascii=False)))
            return True

    def saved_globus_category(self, state):
        from .continuation import same_branch
        from .globus_queue import cursor_scope
        from .models import Store

        if not cursor_scope(state) or state.get('globus_in_menu') is False:
            return None
        category = state['globus_category']
        store = Store.model_validate(state['store'])
        key = pass_key('globus',store.id,'direct',state['query'],category['path'])
        generation = state['globus_generation']
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN')
            found = db.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
            if not found:
                return None
            row = json.loads(found[0])
            published = row.get('published_category') or {}
            if (published != {**category,'generation':generation}
                    or not same_branch(Store.model_validate(row['store']),store)
                    or set(row['ids']) != set(state['seen_ids'])):
                return None
            row['sku_fields'] = {sku:json.loads(data) for sku,data in db.execute('''
                SELECT sku,data FROM globus_field_observations WHERE pass_key=? AND generation=?
            ''',(key,generation))}
            return row

    def globus_field_candidates(self, target, skus):
        from .globus_gallery import conflicting_photo

        if not skus:
            return
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('''
                SELECT f.sku,f.data,p.data FROM globus_field_observations f
                JOIN passes p ON p.key=f.pass_key
                    AND f.generation=json_extract(p.data,'$.published_category.generation')
                WHERE f.sku IN (SELECT value FROM json_each(?)) AND f.pass_key<>?
                    AND json_extract(p.data,'$.source')='globus'
                    AND json_extract(p.data,'$.channel')='direct'
                    AND json_extract(p.data,'$.store.id')=?
                    AND json_extract(f.data,'$.detail.status') IN ('observed','label_missing')
                    AND json_extract(f.data,'$.photo.state') IN ('working','ambiguous_shared')
                    AND json_extract(f.data,'$.reused_from') IS NULL
                    AND NOT EXISTS (
                        SELECT 1 FROM globus_field_observations other
                        WHERE other.pass_key=f.pass_key AND other.generation=f.generation AND other.sku<>f.sku
                            AND json_extract(other.data,'$.photo.state')='working'
                            AND json_extract(other.data,'$.photo.sha256')=json_extract(f.data,'$.photo.sha256')
                    )
                ORDER BY json_extract(f.data,'$.photo.state')='working' DESC,
                         json_extract(f.data,'$.photo.checked_at') DESC, f.pass_key, f.sku
            ''',(json.dumps(skus),target['key'],target['store']['id']))
            for sku, evidence, source in rows:
                entry = json.loads(evidence)
                photo = entry['photo']
                if photo.get('gallery') and conflicting_photo(db,sku,target['store']['id'],photo):
                    continue
                yield sku, entry, json.loads(source)

    def record_globus_fields(self, target, observations):
        from .globus_fields import field_anchors
        from .globus_gallery import conflicting_photo, gallery_photo

        key = target['key']
        generation = target['published_category']['generation']
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            found = db.execute('SELECT data FROM passes WHERE key=?',(key,)).fetchone()
            if not found:
                return False
            row = json.loads(found[0])
            if (row['store'] != target['store'] or row['ids'] != target['ids']
                    or row.get('published_category') != target['published_category']):
                return False
            anchors = field_anchors(row)
            placeholders = ','.join('?' for _ in observations)
            saved = dict(db.execute(f'''SELECT sku,data FROM globus_field_observations
                WHERE pass_key=? AND generation=? AND sku IN ({placeholders})''',(key,generation,*observations)))
            for sku, fields in observations.items():
                if (sku not in anchors or fields.get('variant_anchor') != anchors[sku]
                        or (json.loads(saved[sku]) if sku in saved else None) != target['sku_fields'].get(sku)):
                    return False
                photo = fields['photo']
                if photo.get('gallery'):
                    proof = gallery_photo(photo,anchors[sku],row['store'])
                    if not proof or conflicting_photo(db,sku,row['store']['id'],proof):
                        return False
            db.executemany('INSERT OR REPLACE INTO globus_field_observations VALUES(?,?,?,?)',
                           [(key,generation,sku,json.dumps(fields,ensure_ascii=False))
                            for sku,fields in observations.items()])
            return True

    def fixprice_menu_progress(self, store_id, pfm=None, *, now=None):
        """Count completed leaves of the latest verified pickup menu for this branch."""
        from .ranking import normalized_address

        stamp = time.time() if now is None else now
        today = observation_day(stamp)
        with closing(sqlite3.connect(self.path)) as db:
            records = db.execute("""SELECT data FROM passes
                WHERE json_extract(data, '$.source')='fixprice'
                  AND json_extract(data, '$.channel')='direct'
                  AND json_extract(data, '$.scope')='published_product_category'
                  AND json_extract(data, '$.store.id')=?
                  AND (? IS NULL OR json_extract(data, '$.published_category.pfm')=?)""", (store_id,pfm,pfm)).fetchall()
        observed = []
        for data, in records:
            row = json.loads(data)
            menu = row['published_category'].get('menu') or {}
            seen = card_observed_time(menu.get('observed_at'))
            if seen is not None and seen <= stamp and observation_day(seen)==today and row['day']==today:
                observed.append((seen,row,menu))
        if not observed:
            return None
        latest = max(seen for seen,_,_ in observed)
        active = [(row,menu) for seen,row,menu in observed if seen==latest]
        identities = {(menu['fingerprint'],row['published_category']['pfm'],normalized_address(row['store'].get('address')))
                      for row,menu in active}
        if len(identities)!=1:
            return None
        fingerprint, active_pfm, address = identities.pop()
        if not address:
            return None
        menu = active[0][1]
        leaves = {(leaf['id'],leaf['path']) for leaf in menu['categories']}
        complete = {}
        parent = None
        for _, row, compared_menu in observed:
            category = row['published_category']
            if (compared_menu['fingerprint'] != fingerprint
                    or category['pfm'] != active_pfm
                    or normalized_address(row['store'].get('address')) != address
                    or not 0 <= stamp-row['last_observed_at'] <= 86400):
                continue
            if category.get('kind') == 'food_root':
                if parent is None or row['last_attempt_at'] > parent['last_attempt_at']:
                    parent = row
                continue
            leaf = category['category_id'],category['path']
            if leaf in leaves and row['complete'] and category.get('menu_verified_from_start'):
                previous = complete.get(leaf)
                if previous is None or row['last_observed_at'] > previous['last_observed_at']:
                    complete[leaf] = row
        return {'observed_at':menu['observed_at'], 'fingerprint':fingerprint, 'declared_leaf_count':len(leaves),
                'completed_leaf_count':len(complete), 'completed_leaf_ids':sorted(ident for ident,_ in complete),
                'remaining_leaves':[leaf for leaf in menu['categories'] if (leaf['id'],leaf['path']) not in complete],
                'listing_evidence':fixprice_listing_evidence(complete.values()),
                'parent':fixprice_parent_progress(parent,complete,len(leaves)),
                'full_assortment_verified':False}

    def bristol_menu_progress(self, store_id, *, now=None):
        """Summarize the latest observed food menu and its category passes for one Bristol branch."""
        from .bristol_photos import BristolPhotos, category_targets
        from .ranking import normalized_address

        def category_identity(category, id_field='id'):
            return (category[id_field],category['title'],category['slug'],
                    category.get('parent_id'),category.get('parent_title'))

        stamp = time.time() if now is None else now
        today = observation_day(stamp)
        with closing(sqlite3.connect(self.path)) as db:
            records = db.execute("""SELECT data FROM passes
                WHERE json_extract(data, '$.source')='bristol'
                  AND json_extract(data, '$.channel')='direct'
                  AND json_extract(data, '$.scope')='published_product_category'
                  AND json_extract(data, '$.accounting_version')=2
                  AND json_extract(data, '$.day')=?
                  AND CAST(json_extract(data, '$.store.id') AS TEXT)=?""", (today, str(store_id))).fetchall()

        observed, restarts = [], []
        for data, in records:
            row = json.loads(data)
            category = row.get('published_category') or {}
            menu = category.get('bristol_food_menu')
            address = normalized_address(row['store'].get('address'))
            if not menu:
                if (address and category and row['pages']==0 and row['next_offset']==0
                        and row['last_attempt_at'] <= stamp):
                    restarts.append((address,row))
                continue
            seen = card_observed_time(menu['observed_at'])
            if (address and seen is not None and 0 <= stamp-seen <= 86400 and observation_day(seen)==today
                    and seen <= row['last_attempt_at'] <= stamp):
                observed.append((seen, address, row, menu))
        if not observed:
            return None

        latest = max(seen for seen, _, _, _ in observed)
        active = [(address, row, menu) for seen, address, row, menu in observed if seen == latest]
        identities = {(address, menu['fingerprint'], menu['retailer_menu_rows'],
                       frozenset(category_identity(item) for item in menu['categories']))
                      for address, _, menu in active}
        if len(identities)!=1:
            return None
        address, fingerprint, _, categories = identities.pop()
        _, menu_row, menu = active[0]

        passes = {}
        eligible = [(seen_address,row) for _,seen_address,row,seen_menu in observed
                    if seen_menu['fingerprint']==fingerprint]
        for observed_address, row in (*eligible, *restarts):
            if observed_address != address:
                continue
            category = row['published_category']
            identity = category_identity(category,'category_id')
            if identity not in categories:
                continue
            previous = passes.get(identity)
            recency = row['started_at'], row['last_attempt_at']
            if previous and (previous['started_at'], previous['last_attempt_at']) >= recency:
                continue
            passes[identity] = row

        photos = BristolPhotos(self.path.parent).read(
            {target for row in passes.values() for target in category_targets(row).values()}, stamp)
        counts, memberships, priced = Counter(), Counter(), set()
        groups = []
        for item in menu['categories']:
            row = passes.get(category_identity(item), {})
            ids = set(row.get('ids', ()))
            prices = ids & row.get('sku_prices', {}).keys()
            memberships.update(ids)
            priced.update(prices)
            end_reached = (row.get('end_reached') and row['starts_at_zero'] and not row.get('total_changed')
                           and not row.get('duplicate_or_invalid_ids')
                           and row['published_category']['head_verified'] is True)
            if end_reached:
                status = 'known_complete' if row['complete'] else 'end_reached'
            else:
                status = 'in_progress' if row else 'missing'
            counts[status] += 1
            group = {**item, 'status':status, 'unique_products_read':len(ids),
                     'with_saved_price_evidence':len(prices),
                     'declared_sku_total':None if row.get('total_changed') else row.get('total')}
            if 'sku_card_observations' in row:
                group['catalog_field_coverage'] = bristol_category_fields(row, photos)
            groups.append(group)

        return {'store':menu_row['store'], 'observed_at':menu['observed_at'], 'fingerprint':fingerprint,
                'retailer_menu_rows':menu['retailer_menu_rows'], 'observed_food_category_count':len(groups),
                'categories':groups, 'missing_category_count':counts['missing'],
                'started_category_count':len(groups)-counts['missing'],
                'end_reached_category_count':counts['end_reached']+counts['known_complete'],
                'known_complete_category_count':counts['known_complete'],
                'listing_evidence':{
                    'rows_across_categories':sum(memberships.values()), 'unique_skus':len(memberships),
                    'skus_in_multiple_categories':sum(count > 1 for count in memberships.values()),
                    'overlapping_memberships':sum(memberships.values())-len(memberships),
                    'skus_with_saved_price_evidence':len(priced),
                }, 'full_assortment_verified':False}

    def rows(self):
        from .bristol_photos import BristolPhotos, category_targets as bristol_photo_targets
        from .deep_catalog import branch_card_freshness
        from .dixy_progress import addressed_pass, pass_field_coverage as dixy_field_coverage
        from .edadeal import PUBLISHED_WINDOW_LIMIT
        from .globus_fields import field_summary as globus_field_summary
        from .globus_package_labels import read_package_labels
        from .magnolia_fields import field_summary
        from .magnolia_field_store import category_field_index, reusable_category_fields
        from .ranking import normalized_address
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN')
            rows=[json.loads(x[0]) for x in db.execute('SELECT data FROM passes')]
            previous_dixy = {key:(address,json.loads(summary)) for key,address,summary in db.execute(
                'SELECT pass_key,address,summary FROM dixy_previous_passes')}
            pending_perekrestok = {}
            for key, raw in db.execute('SELECT pass_key,snapshot FROM perekrestok_category_refreshes'):
                pending = json.loads(raw)
                pending_perekrestok[key] = {
                    'generation':pending['published_category']['generation'],
                    'observed_at':pending.get('last_observed_at'),'observed_skus':len(pending['ids']),
                    'next_offset':pending.get('next_offset'),
                }
            pending_magnolia = {}
            for key, generation, prior_start, raw in db.execute('''
                SELECT pass_key,generation,from_started_at,snapshot FROM magnolia_category_refreshes
                WHERE state='pending' '''):
                pending = json.loads(raw)
                pending_magnolia[key] = {
                    'generation':generation,'from_started_at':prior_start,
                    'observed_at':pending.get('last_observed_at'),'observed_skus':len(pending['ids']),
                    'next_offset':pending.get('next_offset'),
                }
            pending_lenta = {}
            for key, generation, raw in db.execute('SELECT pass_key,generation,snapshot FROM lenta_category_refreshes'):
                pending = json.loads(raw)
                pending_lenta[key] = {'generation':generation,'observed_at':pending['last_observed_at'],
                                      'observed_skus':len(pending['ids']),'next_offset':pending['next_offset']}
            previous_perekrestok = {}
            for key, anchor, replaced_at, raw in db.execute('''
                SELECT a.pass_key, a.generation, a.replaced_at, a.snapshot
                FROM perekrestok_category_archives a
                WHERE NOT EXISTS (SELECT 1 FROM perekrestok_category_archives b
                    WHERE b.pass_key=a.pass_key AND b.replaced_at>a.replaced_at)
                ORDER BY a.generation'''):
                archived = json.loads(raw)
                generation = (archived.get('published_category') or {}).get('generation')
                previous_perekrestok[key] = {
                    'generation':generation,'observed_at':archived.get('last_observed_at'),
                    **({'report_fingerprint':anchor} if generation is None else {}),
                    'replaced_at':replaced_at,'historical':True,'observed_skus':len(archived['ids']),
                    'address_prices':len(archived.get('sku_prices',{})),
                }
            fields = {}
            for key, sku, data in db.execute('''SELECT p.key,f.sku,f.data FROM passes p
                JOIN magnolia_field_observations f ON f.pass_key=p.key
                AND f.generation=json_extract(p.data,'$.started_at')'''):
                fields.setdefault(key,{})[sku] = json.loads(data)
            for key, sku, data in db.execute('''SELECT p.key,f.sku,f.data FROM passes p
                JOIN globus_field_observations f ON f.pass_key=p.key
                AND f.generation=json_extract(p.data,'$.published_category.generation')
                WHERE json_extract(p.data,'$.source')='globus' '''):
                fields.setdefault(key,{})[sku] = json.loads(data)
        now=time.time()
        clock = datetime.fromtimestamp(now, timezone.utc)
        bristol_photos = BristolPhotos(self.path.parent).read(
            {target for row in rows for target in bristol_photo_targets(row).values()}, now)
        magnolia_fields = category_field_index(rows,fields,now)
        dixy_fields = dixy_field_coverage(self.path.parent,rows,now)
        globus_packages = read_package_labels(self.path.parent) if any(r['source']=='globus' for r in rows) else {}
        lenta_rows = [r for r in rows if r['source']=='lenta' and r.get('scope')=='published_product_category']
        lenta_fields = {}
        if lenta_rows:
            from .lenta_category_fields import category_field_coverage as lenta_field_coverage
            lenta_fields = lenta_field_coverage(self.path.parent,lenta_rows,now)
        category_rows = [r for r in rows if r['source']=='perekrestok' and r.get('scope')=='selected_store_category_feed']
        perekrestok_fields = {}
        if category_rows:
            from .perekrestok_progress import category_field_coverage
            perekrestok_fields = category_field_coverage(self.path.parent,category_rows,now)
        for r in rows:
            branch_cards = r['source']=='amwine' and r.get('scope') in ('category_then_branch_cards','suggestions_then_branch_cards')
            winelab_search = r['source']=='winelab' and r['channel']=='direct' and r.get('scope')=='search_results'
            x5_stock = r['source']=='pyaterochka' and r['channel']=='direct'
            kb_stock = r['source']=='krasnoe_beloe' and r['channel']=='direct' and r['scope'] in {
                'city_search_then_mobile_store_prices','city_category_then_mobile_store_prices'}
            if addressed_pass(r) and (previous := previous_dixy.get(r['key'])):
                address, summary = previous
                if address == normalized_address(r['store'].get('address')):
                    r['previous_pass'] = summary
            if r['key'] in dixy_fields:
                r['catalog_field_coverage'] = dixy_fields[r['key']]
            if r['key'] in perekrestok_fields:
                r['catalog_field_coverage'] = perekrestok_fields[r['key']]
                if previous := previous_perekrestok.get(r['key']):
                    r['previous_pass'] = previous
                if pending := pending_perekrestok.get(r['key']):
                    r['refresh_pending'] = pending
                r.pop('variant_anchors',None)
                r['physical_shelf_verified'] = False
                r['single_retailer_revision_verified'] = False
            if r['source']=='bristol' and r.get('scope')=='published_product_category':
                r['catalog_field_coverage'] = bristol_category_fields(r, bristol_photos)
                r.pop('sku_card_observations',None)
                r['physical_shelf_verified'] = False
            if r['source']=='lenta' and (pending := pending_lenta.get(r['key'])):
                r['refresh_pending'] = pending
            if r['source']=='ozon_fresh' and r['channel']=='delivery_catalog' and r.get('scope')=='delivery_search':
                r.update(ozon_delivery_fields(r))
                r.pop('sku_card_observations',None)
                r['physical_shelf_verified'] = False
            if branch_cards:
                r['catalog_field_coverage'] = amwine_card_fields(r)
                r['physical_shelf_verified'] = False
            if winelab_search:
                r['catalog_field_coverage'] = winelab_card_fields(r)
                r['physical_shelf_verified'] = False
            if branch_cards or winelab_search or r['key'] in perekrestok_fields or x5_stock or kb_stock:
                r['freshness'] = branch_card_freshness(r['ids'],r.get('sku_prices',{}),
                    r.get('sku_card_observations',{}),clock)
            if x5_stock or kb_stock:
                r['physical_shelf_verified'] = False
            if r['source']=='magnolia' and r.get('scope')=='published_product_category':
                if (pending := pending_magnolia.get(r['key'])) and pending['from_started_at']==r['started_at']:
                    r['refresh_pending'] = pending
                r['sku_fields'] = fields.get(r['key'],{})
                r['reused_fields'] = reusable_category_fields(r,magnolia_fields,now)
                r.update(field_summary(r))
                r.pop('variant_anchors',None)
                r.pop('sku_fields',None)
                r.pop('reused_fields',None)
            if r['source']=='globus' and r.get('published_category'):
                r['sku_fields'] = fields.get(r['key'],{})
                r.update(globus_field_summary(r, globus_packages))
                r.pop('variant_anchors',None)
                r.pop('sku_fields',None)
                cards = r.pop('sku_card_observations',{})
                exact = {sku:card for sku,card in cards.items() if card.get('exact_variant') is True}
                statuses = ('available','temporarily_unavailable','unavailable')
                r['freshness'] = branch_card_freshness(r['ids'],r.get('sku_prices',{}),exact,clock,
                                                       stock_statuses={status:status for status in statuses})
                r['catalog_availability_counts'] = dict(Counter(card['published_availability'] for card in cards.values()))
                r['catalog_availability_counts']['unknown'] = len(r['ids']) - len(cards)
                r['physical_shelf_verified'] = False
                r['single_retailer_revision_verified'] = False
            if r['key'] in lenta_fields:
                r.update(lenta_fields[r['key']])
                r.pop('variant_anchors',None)
            if r['source']=='dixy' and (cards := r.pop('sku_card_observations',None)) is not None:
                buyable = sum(card.get('website_buyable') is True for card in cards.values())
                not_buyable = sum(card.get('website_buyable') is False for card in cards.values())
                r['dixy_card_observations'] = {
                    'exact_cards':len(cards),
                    'website_buyable':buyable, 'website_not_buyable':not_buyable,
                    'website_buyability_unknown':len(r['ids'])-buyable-not_buyable,
                    'with_order_step':sum('order_step' in card for card in cards.values()),
                    'with_complete_nutrition':sum(all(key in card.get('nutrition',{}) for key in
                                                      ('basis','kcal','protein','fat','carbs')) for card in cards.values()),
                    'with_photo_candidate':sum(bool(card.get('photo_candidates')) for card in cards.values()),
                    'physical_stock_verified':False,
                }
            r['unique_products_read']=len(r.pop('ids'));r['age_seconds']=now-r.get('last_observed_at',r['started_at'])
            if category := r.get('published_category'):
                category.pop('pfm',None)
                if menu := category.get('menu'):
                    menu.pop('categories',None)
                if menu := category.get('bristol_food_menu'):
                    menu.pop('categories',None)
            if (memberships := r.pop('sku_categories',None)) is not None:
                counts = Counter(category for categories in memberships.values() for category in categories)
                r['categories'] = [{'category_id':category, 'observed_unique_skus':size, 'expected_skus':None}
                                   for category,size in sorted(counts.items())]
                r['sku_category_observations'] = {
                    'skus_with_category':sum(bool(categories) for categories in memberships.values()),
                    'skus_without_category_in_feed':sum(not categories for categories in memberships.values()),
                    'skus_without_category_record':r['unique_products_read']-len(memberships),
                    'skus_in_multiple_categories':sum(len(categories)>1 for categories in memberships.values()),
                    'category_tree_verified':False,
                }
            if (saved_prices := r.pop('sku_prices',None)) is not None:
                r['sku_price_observations'] = {
                    'with_saved_price_evidence':len(saved_prices),
                    'without_saved_price_evidence':r['unique_products_read']-len(saved_prices),
                }
                if r['source']=='fixprice':
                    r['sku_price_observations']['outside_food_scope'] = sum(
                        reason=='outside_food_scope' for reason in r.get('sku_price_gaps',{}).values())
                    labels = [price['nutrition'] for price in saved_prices.values()
                              if price.get('nutrition_observed_at') and price.get('nutrition_scope') in ('product','variant')]
                    r['sku_nutrition_observations'] = {
                        'with_label_values':len(labels),
                        'with_complete_macros':sum(all(label.get(field) is not None for field in ('kcal','protein','fat','carbs'))
                                                   for label in labels),
                        'priced_skus':len(saved_prices),
                    }
            if (saved_cards := r.pop('sku_card_observations',None)) is not None:
                counts = Counter(card['published_availability'] for card in saved_cards.values())
                r['card_observations'] = {
                    'checked_for_availability':len(saved_cards),
                    'seller_in_stock':counts['in_stock'], 'seller_out_of_stock':counts['out_of_stock'],
                    'seller_limited':counts['limited'], 'seller_unknown':counts['unknown'],
                    'nutrition_not_read':sum(card.get('nutrition_status')=='not_read' for card in saved_cards.values()),
                    'physical_stock_verified':False,
                }
                if kb_stock:
                    r['card_observations'].update(
                        availability_conflicts=sum(card.get('availability_reason')=='availability_signals_conflict'
                                                   for card in saved_cards.values()),
                        without_exact_availability_row=r['unique_products_read']-len(saved_cards),
                    )
                if branch_cards:
                    nutrition_states = Counter(card.get('nutrition_status') for card in saved_cards.values())
                    r['card_observations'].update(nutrition_partial=nutrition_states['partial'],
                                                  nutrition_unconfirmed=nutrition_states['unconfirmed'])
                fixprice_category = r['source']=='fixprice' and r['scope']=='published_product_category'
                if fixprice_category or r['source']=='winelab' or x5_stock:
                    r['card_observations'].update(
                        with_catalog_quantity=sum(card.get('catalog_quantity') is not None for card in saved_cards.values()),
                        zero_catalog_quantity=sum(card.get('catalog_quantity')==0 for card in saved_cards.values()),
                    )
                if x5_stock:
                    r['card_observations'].update(
                        seller_unknown=r['unique_products_read']-len(saved_cards),
                        with_availability_flag=sum('reported_available' in card for card in saved_cards.values()),
                    )
                if fixprice_category:
                    r['card_observations'].update(
                        declared_multi_variant_rows=sum((card.get('declared_variant_count') or 0)>1
                                                        for card in saved_cards.values()),
                        other_card_categories=sum(card.get('native_category_id') is not None
                                                  and card['native_category_id']!=card['category_id']
                                                  for card in saved_cards.values()),
                    )
                if r['source']=='winelab':
                    r['card_observations'].update(
                        seller_preorder=sum(card.get('preorder') is True for card in saved_cards.values()),
                        seller_order_blocked=sum(card.get('order_blocked') is True for card in saved_cards.values()),
                    )
            if (saved_gaps := r.pop('sku_price_gaps',None)) is not None:
                r['unresolved_price_reasons'] = dict(sorted(Counter(saved_gaps.values()).items()))
            r['fresh']=bool(r.get('last_observed_at')) and 0<=r['age_seconds']<=86400 and now-r['started_at']<=86400
            r['window_limited'] = r['channel']=='edadeal' and (r.get('total') or 0)>=PUBLISHED_WINDOW_LIMIT
            if r['window_limited'] or r.get('accounting_version')!=2:
                r['complete']=False
                r['last_complete_at']=None
            # Counts from a tail or a changed total cannot prove a complete scan.
            known=(r.get('accounting_version')==2 and r.get('total') is not None and r['starts_at_zero']
                and not r.get('total_changed') and not r.get('duplicate_or_invalid_ids') and not r['window_limited']
                and r['unique_products_read']<=r['total'])
            if r['complete']:
                r['percent'] = 100
            elif known and 0 <= r['unique_products_read'] < r['total']:
                r['percent'] = min(99.9, round(100 * r['unique_products_read'] / r['total'], 1))
            else:
                r['percent'] = None
            r['remaining_rows']=max(0,r['total']-r['unique_products_read']) if known else None
            can_continue = r.get('next_offset') is not None and r['remaining_rows'] is not None
            r['estimated_remaining_work_seconds']=round(r['remaining_rows']*r['seconds_per_row']) if can_continue and r.get('seconds_per_row') else None
            work=r['estimated_remaining_work_seconds']
            page_slots=math.ceil(r['remaining_rows']/800) if r['source']=='magnit' and can_continue else None
            r['minimum_daily_slots']=max(math.ceil(work/75),page_slots or 0) if work is not None else page_slots
            r['deadline_status']='cannot_estimate' if r['minimum_daily_slots'] is None else 'exceeds_one_daily_slot' if r['minimum_daily_slots']>1 else 'fits_one_daily_slot_if_prioritized'
            r['scope']='publisher_window' if r['window_limited'] else r.get('scope') or (
                'published_promotions' if r['channel']=='edadeal' else 'search_results' if r['query'] else 'published_catalog')
            r['full_assortment_verified']=False
            if r.get('accounting_version')!=2:
                r['remaining_description']='История прежнего учёта. Нужен новый проход'
                r['pages']=None
            elif r.get('duplicate_or_invalid_ids') or r.get('total_changed'):
                r['remaining_description']='Список изменился или содержит повторы'
            elif r['scope']=='published_city_category' and not r['complete']:
                r['remaining_description']='Городская выдача категории ещё не подтверждена целиком'
            elif r.get('next_offset') is not None:
                r['remaining_description']='Остались страницы или карточки'
            elif r['complete']:
                r['remaining_description']='Проход по этому источнику завершён'
            elif (r.get('end_reached') and
                  (slots := r.get('amwine_listing_slots') or r.get('amwine_card_slots')) and slots['rows_without_article']):
                r['remaining_description']=f"Дошли до конца. Строк без подтверждённого артикула: {slots['rows_without_article']}"
                r['deadline_status'] = 'source_omitted_rows'
            elif r.get('end_reached') and r.get('remaining_rows') and r.get('page_gaps'):
                r['remaining_description']=f"Дошли до конца. Источник пропустил {r['remaining_rows']} строк в прочитанных окнах"
                r['deadline_status'] = 'source_omitted_rows'
            elif r.get('end_reached'):
                r['remaining_description']='Дошли до конца. Полнота прохода неизвестна'
            else:
                r['remaining_description']='Полнота прохода неизвестна'
            rows_label = {'network_index_then_store_article_prices':'артикулов индекса проверено',
                          'published_city_category':'артикулов в городском каталоге прочитано'}.get(r['scope'],'товаров прочитано')
            r['label']=f"{r['unique_products_read']} {rows_label}"+(f" / {r['total']} по источнику" if r.get('total') is not None else '; общий размер неизвестен')+(' · поиск: '+r['query'] if r['query'] else '')+(' · наблюдения устарели' if not r['fresh'] else '')
            if r['window_limited']:
                r['remaining_description'] += f' · Едадил ограничил эту выдачу {PUBLISHED_WINDOW_LIMIT} строками'
        return rows


def queue_priority(row,wanted=()):
    """Aging prevents small/nearby tasks from starving other branches."""
    age=max(0,time.time()-row.get('last_attempt',0));store=row['state'].get('store') or {}
    wish=(row['source'],str(store.get('id'))) in wanted
    remaining=row.get('remaining_rows');small=1/(1+remaining/40) if isinstance(remaining,(int,float)) else 0
    nearby=max(0,1-(store.get('distance_m') or 3000)/3000)
    return age/3600+8*wish+2*nearby+small
