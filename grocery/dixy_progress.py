"""Field evidence for the exact address cards observed during a Dixy pass."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from math import isfinite
import re
from urllib.parse import urljoin, urlsplit

from .catalog_fields import catalog_field_coverage
from .catalog_progress import card_observed_time
from .deep_catalog import kbju_complete
from .dixy import BASE, article_code, card_category, category_name, dixy_article_anchor, linked_article, same_address
from .dixy_detail_fields import dixy_photo_urls, preferred_nutrition
from .dixy_field_store import DixyProductFields, current_field, explicit_label, photo_matches_candidates, product_key
from .market import canonical_text
from .normalize import amount_from_name
from .ranking import normalized_address


ANCHOR_SCOPE = 'network_index_then_store_article_prices'
PRICE_CONTEXT = {
    'dixy_http_store':('direct','dixy_http_address_card'),
    'dixy_web_store':('dixy_web_store','native_store_directory_and_product_address'),
}
PRICE_GAPS = ('price_hidden', 'numeric_price_missing', 'weighted_price_unverified')
LATEST_PRICE_STATES = ('confirmed', *PRICE_GAPS, 'conflicting', 'unverified')


def addressed_pass(row):
    return (row.get('source') == 'dixy' and row.get('scope') == ANCHOR_SCOPE
            and row.get('channel') in PRICE_CONTEXT)


def address_field_anchors(row, *, as_of=None):
    anchors = {}
    if not addressed_pass(row):
        return anchors
    store = row['store']
    store_id = str(store['id'])
    indexed = set(row['ids'])
    for article, evidence in row.get('sku_prices', {}).items():
        if article not in indexed or not isinstance(evidence,dict):
            continue
        price = evidence.get('price_rub')
        context = (evidence.get('sales_channel'),evidence.get('price_context_method'))
        stamp = card_observed_time(evidence.get('observed_at'))
        # Older address quotes remain evidence of what the selected catalog displayed.
        catalog_quote = (row['channel'] == 'dixy_web_store' and 'price_audience' not in evidence
                         and evidence.get('legacy_address_quote') is True)
        if (context != PRICE_CONTEXT[row['channel']] or evidence.get('price_basis') != 'package'
                or not (evidence.get('price_audience') == 'public' or catalog_quote) or type(price) not in (int,float)
                or not isfinite(price) or price <= 0 or stamp is None or as_of is not None and stamp > as_of
                or not re.fullmatch(r'[0-9]+',str(evidence.get('id','')))
                or not isinstance(evidence.get('name'),str) or not evidence['name'].strip()
                or linked_article(evidence) != article_code(article)):
            continue
        url = urlsplit(urljoin(BASE,evidence['url']))._replace(query='',fragment='').geturl()
        anchors[article] = {'product_id':str(evidence['id']), 'title':evidence['name'], 'url':url,
                            'price_rub':price, 'price_observed_at':evidence['observed_at']}
    for article, evidence in row.get('sku_card_observations', {}).items():
        if article not in indexed or not isinstance(evidence,dict):
            continue
        title, product_id = evidence.get('exact_name'), evidence.get('product_id')
        stamp = card_observed_time(evidence.get('observed_at'))
        if (stamp is None or as_of is not None and stamp > as_of
                or evidence.get('sku') != article or evidence.get('store_id') != store_id
                or not same_address(evidence.get('store_address'),store['address'])
                or not dixy_article_anchor({'id':article, 'name':title})
                or not isinstance(product_id,str) or not re.fullmatch(r'[1-9][0-9]*',product_id)
                or linked_article(evidence) != article_code(article)):
            continue
        url = urlsplit(urljoin(BASE,evidence['url']))._replace(query='',fragment='').geturl()
        card_variant = {'product_id':product_id, 'title':title, 'url':url}
        anchor = anchors.setdefault(article,card_variant)
        if (anchor['product_id'] != product_id or anchor['url'] != url
                or canonical_text(anchor['title']) != canonical_text(title)
                or amount_from_name(anchor['title']) != amount_from_name(title)):
            price_at = card_observed_time(anchor['price_observed_at'])
            if price_at >= stamp:
                if price_at == stamp:
                    del anchors[article]
                continue
            # The later address card confirms its other variant only. Keep the
            # original price in the ledger without assigning it to this card.
            anchors[article] = anchor = card_variant
        anchor['address_observed_at'] = evidence['observed_at']
        photos = evidence.get('photo_candidates')
        if isinstance(photos,list):
            candidates = dixy_photo_urls({'previews':[{'src':url} for url in photos]})[:2]
            if candidates:
                anchor['address_photo_candidates'] = candidates
        if explicit_label(evidence.get('nutrition')):
            anchor['address_nutrition'] = evidence['nutrition']
    return dict(sorted(anchors.items()))


def distinct_photo_keys(photos):
    """A shared URL or identical image cannot distinguish different variants."""
    urls = Counter(photo['url'] for photo in photos.values())
    digests = Counter(photo['sha256'] for photo in photos.values())
    return {key for key,photo in photos.items() if urls[photo['url']]==digests[photo['sha256']]==1}


def exact_nutrition(anchor, saved, read_at):
    """Use a complete older label only while a newer partial label agrees with it."""
    address, address_stamp = anchor.get('address_nutrition'), anchor.get('address_observed_at')
    address_at = current_field(address_stamp,read_at) if address else None
    if saved is None:
        return (address,address_stamp) if address_at is not None else (None,None)
    label, stamp = saved
    public = label.model_dump(include={'basis','kcal','protein','fat','carbs','fiber','ranges'},exclude_none=True)
    if not public['ranges']:
        public.pop('ranges')
    if address_at is None:
        return public, stamp
    newer, older = (address,public) if address_at >= card_observed_time(stamp) else (public,address)
    chosen = preferred_nutrition(newer,older)
    return chosen, address_stamp if chosen is address else stamp


def pass_field_coverage(runtime, rows, read_at):
    passes = {}
    keys = set()
    for row in rows:
        if not addressed_pass(row):
            continue
        exact = [(key, anchor) for article,anchor in address_field_anchors(row,as_of=read_at).items()
                 if (key := product_key(article,anchor['product_id'],anchor['title'],anchor['url']))]
        passes[row['key']] = exact
        keys.update(key for key,_ in exact)
    reusable = DixyProductFields(runtime).lookup_observations(keys,read_at)

    summaries = {}
    for run, exact in passes.items():
        verified, priced, labels, photos = set(), set(), {}, {}
        for key, anchor in exact:
            verified.add(key)
            if 'price_observed_at' in anchor:
                priced.add(key)
            saved_label, photo = reusable.get(key,(None,None))
            label, _ = exact_nutrition(anchor,saved_label,read_at)
            if kbju_complete(label):
                labels[key] = label['basis']
            if photo_matches_candidates(photo,anchor.get('address_photo_candidates')):
                photos[key] = photo

        summaries[run] = catalog_field_coverage(verified,price=priced,exact_name=verified,nutrition=labels,
                                                working_photo=distinct_photo_keys(photos))
    return summaries


def latest_price_observation(anchors):
    prices, cards = defaultdict(set), defaultdict(set)
    for anchor in anchors:
        if (observed := card_observed_time(anchor.get('price_observed_at'))) is not None:
            prices[observed].add((anchor['price_rub'], anchor['requires_loyalty']))
        if (observed := card_observed_time(anchor.get('address_observed_at'))) is not None:
            cards[observed].add(anchor.get('price_gap') or 'unverified')
    latest = max(prices.keys() | cards.keys())
    quotes = prices.get(latest,set())
    states = cards.get(latest,set()) - {'unverified'}
    if len(quotes) + len(states) > 1:
        return 'conflicting', latest
    if quotes:
        return 'confirmed', latest
    return next(iter(states),'unverified'), latest


def price_read_summary(keys, observations, cutoff):
    counts = Counter()
    recent_confirmed = 0
    for key in keys:
        state, stamp = observations[key]
        counts[state] += 1
        recent_confirmed += state == 'confirmed' and stamp >= cutoff
    return {'total':len(keys), 'confirmed_last_24h':recent_confirmed,
            'states':{state:counts[state] for state in LATEST_PRICE_STATES}}


def branch_field_coverage(runtime, rows, read_at):
    """Union exact variants from the saved search passes of each branch/channel."""
    recent_cutoff = read_at-86400
    website_names = {True:'buyable',False:'not_buyable',None:'unknown'}
    groups = defaultdict(list)
    for row in rows:
        store = row['store']
        address = normalized_address(store.get('address'))
        if addressed_pass(row) and address:
            groups[(str(store['id']),address,row['channel'])].append(row)

    branches = []
    for (_,_,channel), passes in sorted(groups.items()):
        evidence = defaultdict(list)
        for row in passes:
            cards = row.get('sku_card_observations',{})
            for article, anchor in address_field_anchors(row,as_of=read_at).items():
                if key := product_key(article,anchor['product_id'],anchor['title'],anchor['url']):
                    card = cards[article] if 'address_observed_at' in anchor else {}
                    if 'price_observed_at' in anchor:
                        anchor['requires_loyalty'] = row['sku_prices'][article].get('requires_loyalty') is True
                    reason = card.get('price_gap') or row.get('sku_price_gaps',{}).get(article)
                    if reason in PRICE_GAPS and card:
                        anchor['price_gap'] = reason
                    evidence[key].append((anchor,card))
        reusable = DixyProductFields(runtime).lookup_observations(evidence,read_at)
        prices, latest_prices, labels, photos = {}, {}, {}, {}
        website, recent_website = Counter(), Counter()
        categories = defaultdict(set)
        category_names = defaultdict(set)
        conflicting_categories = 0
        for key, observations in evidence.items():
            anchors = [anchor for anchor,_ in observations]
            latest_prices[key] = latest_price_observation(anchors)
            times = [card_observed_time(anchor['price_observed_at']) for anchor in anchors if 'price_observed_at' in anchor]
            if times:
                prices[key] = max(times)
            dated_cards = [(card_observed_time(anchor['address_observed_at']),card)
                           for anchor,card in observations if 'address_observed_at' in anchor]
            latest = max((stamp for stamp,_ in dated_cards),default=None)
            latest_cards = [card for stamp,card in dated_cards if stamp == latest]
            signals = (card.get('website_buyable') for card in latest_cards)
            flags = {value if type(value) is bool else None for value in signals}
            status = website_names[next(iter(flags))] if len(flags) == 1 else 'unknown'
            website[status] += 1
            recent_website[status if latest is not None and latest >= recent_cutoff else 'unknown'] += 1
            category_ids = {card_category({'section_id':card.get('category_id')}) for card in latest_cards}
            if len(category_ids) == 1 and None not in category_ids:
                category = next(iter(category_ids))
                categories[category].add(key)
                category_names[category].update(label for card in latest_cards
                                                if (label := category_name(card.get('category_name'))))
            elif len(category_ids-{None}) > 1:
                conflicting_categories += 1

            saved_label, photo = reusable.get(key,(None,None))
            label_anchors = [anchor for anchor in anchors if 'address_nutrition' in anchor]
            anchor = max(label_anchors,key=lambda a:card_observed_time(a['address_observed_at']),default={})
            label_time = card_observed_time(anchor.get('address_observed_at'))
            if not any(card_observed_time(other['address_observed_at']) == label_time
                       and other['address_nutrition'] != anchor['address_nutrition'] for other in label_anchors):
                label, _ = exact_nutrition(anchor,saved_label,read_at)
                if kbju_complete(label):
                    labels[key] = label['basis']
            if photo and all(photo_matches_candidates(photo, anchor.get('address_photo_candidates'))
                             for anchor in anchors if card_observed_time(anchor.get('address_observed_at')) == latest):
                photos[key] = photo

        latest_pass = max(passes,key=lambda row:row.get('last_observed_at',row['started_at']))
        recent_prices = {key for key,stamp in prices.items() if stamp >= recent_cutoff}
        working_photos = distinct_photo_keys(photos)
        with_category = sum(map(len,categories.values()))
        branches.append({
            'channel':channel,'address':latest_pass['store']['address'],'queries':sorted({row['query'] for row in passes}),
            'overlapping_memberships':sum(map(len,evidence.values()))-len(evidence),
            'catalog_field_coverage':catalog_field_coverage(evidence,price=prices,exact_name=evidence,
                nutrition=labels,working_photo=working_photos),
            'dated_price_last_24h':{'confirmed':len(recent_prices),'total':len(evidence)},
            'latest_price_observation':price_read_summary(evidence,latest_prices,recent_cutoff),
            'latest_dated_price_at':datetime.fromtimestamp(max(prices.values()),timezone.utc).isoformat() if prices else None,
            'website_buyability':{key:website[key] for key in website_names.values()},
            'website_buyability_last_24h':{key:recent_website[key] for key in website_names.values()},
            'published_categories':[
                {'category_id':category,
                 **({'category_name':next(iter(category_names[category]))} if len(category_names[category]) == 1 else {}),
                 'catalog_field_coverage':catalog_field_coverage(keys,price=prices,exact_name=keys,
                    nutrition={key:labels[key] for key in keys & labels.keys()}, working_photo=working_photos),
                 'dated_price_last_24h':{'confirmed':len(keys & recent_prices),'total':len(keys)},
                 'latest_price_observation':price_read_summary(keys,latest_prices,recent_cutoff)}
                for category,keys in sorted(categories.items())
            ],
            'category_membership':{'with_category':with_category,'missing_category':len(evidence)-with_category-conflicting_categories,
                                   'conflicting_latest_category':conflicting_categories,'category_tree_verified':False},
            'full_assortment_verified':False,
        })
    return branches
