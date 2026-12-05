"""Verify public images from saved, address-bound Bristol category cards."""

import asyncio
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time

import httpx

from .budget import Budget, BudgetClient, BudgetExceeded, current_budget
from .normalize import amount_from_name, assorted_product, clean
from .product_media import image_url, verified_photo, verify_photo


SOURCE = 'bristol'
SCOPE = 'published_product_category'
MAX_AGE = 30 * 86400


def category_targets(row):
    if (row.get('source') != SOURCE or row.get('channel') != 'direct' or row.get('scope') != SCOPE
            or not row.get('published_category')):
        return {}
    targets = {}
    for sku in row.get('ids', []):
        card = row.get('sku_card_observations', {}).get(sku, {})
        name, url = card.get('name'), image_url(SOURCE, card.get('photo_candidate'))
        if not (isinstance(name, str) and url and isinstance(sku, str) and re.fullmatch(r'[1-9][0-9]{0,15}', sku)):
            continue
        amount, unit = amount_from_name(name)
        if (unit in ('g', 'ml', 'piece') and amount and not assorted_product(name)
                and (amount, unit) == (card.get('package_amount'), card.get('package_unit'))):
            targets[sku] = (sku, clean(name).casefold(), amount, unit, url)
    return targets


def working_category_photos(targets, proofs):
    url_counts = Counter(target[-1] for target in targets.values())
    matched = {sku: proofs[target]['sha256'] for sku, target in targets.items() if target in proofs}
    checksums = Counter(matched.values())
    return {sku for sku, digest in matched.items()
            if url_counts[targets[sku][-1]] == checksums[digest] == 1}


def identity(target):
    return json.dumps(target, ensure_ascii=False)


class BristolPhotos:
    def __init__(self, runtime):
        self.path = Path(runtime) / 'bristol-photos.sqlite3'

    def read(self, targets, now):
        from .catalog_progress import card_observed_time

        if not targets or not self.path.is_file():
            return {}
        keys = {identity(target): target for target in targets}
        found = {}
        try:
            with closing(sqlite3.connect(f'{self.path.resolve().as_uri()}?mode=ro', uri=True, timeout=0.25)) as db:
                entries = list(keys)
                for start in range(0, len(entries), 200):
                    window = entries[start:start + 200]
                    placeholders = ','.join('?' for _ in window)
                    for key, stamp, raw in db.execute(f'''SELECT identity, checked_at, proof FROM photos
                            WHERE identity IN ({placeholders}) AND checked_at BETWEEN ? AND ?''',
                            (*window, now - MAX_AGE, now)):
                        try:
                            proof = verified_photo(SOURCE, json.loads(raw))
                        except (TypeError, ValueError):
                            continue
                        target = keys[key]
                        if proof and proof['url'] == target[-1] and card_observed_time(proof['checked_at']) == stamp:
                            found[target] = proof
        except (OSError, sqlite3.Error):
            return {}
        return found

    def save(self, target, observation):
        from .catalog_progress import card_observed_time

        checked = card_observed_time(observation.get('checked_at'))
        if checked is None or not 0 <= time.time() - checked <= MAX_AGE:
            return False
        proof = verified_photo(SOURCE, observation)
        if proof and proof['url'] != target[-1]:
            return False
        if not proof and observation.get('state') not in ('not_found', 'invalid_image'):
            return False
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS photos(
                identity TEXT PRIMARY KEY, checked_at REAL NOT NULL, proof TEXT NOT NULL)''')
            return bool(db.execute('''INSERT INTO photos VALUES (?,?,?)
                ON CONFLICT(identity) DO UPDATE SET checked_at=excluded.checked_at,proof=excluded.proof
                WHERE excluded.checked_at>photos.checked_at''',
                (identity(target), checked, json.dumps(proof))).rowcount)


async def audit(runtime, pass_key, limit):
    from .preferences import sales_scope_allowed

    if not sales_scope_allowed(SOURCE, 'direct'):
        return {'status': 'excluded_channel'}
    if not re.fullmatch(r'[a-f0-9]{64}', pass_key) or type(limit) is not int or not 1 <= limit <= 8:
        raise ValueError('Некорректный снимок или лимит проверок фото.')
    path = (runtime / 'catalog-progress.sqlite3').resolve()
    with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)) as db:
        record = db.execute('SELECT data FROM passes WHERE key=?', (pass_key,)).fetchone()
    if not record:
        return {'status': 'snapshot_missing'}
    row = json.loads(record[0])
    if not (targets := category_targets(row)):
        return {'status': 'no_exact_photo_candidates'}
    photos = BristolPhotos(runtime)
    saved = photos.read(list(targets.values()), time.time())
    url_counts = Counter(target[-1] for target in targets.values())
    pending = [target for target in targets.values() if target not in saved and url_counts[target[-1]] == 1]
    outcomes = Counter()
    budget = Budget(2 * limit, parent=current_budget.get())
    token = current_budget.set(budget)
    try:
        async with BudgetClient(follow_redirects=False) as http:
            for target in pending[:limit]:
                if outcomes:
                    await asyncio.sleep(1)
                try:
                    observed = await verify_photo(http, SOURCE, target[-1])
                except httpx.HTTPStatusError as failure:
                    return {'status': 'source_refused', 'http_status': failure.response.status_code,
                            'outcomes': dict(outcomes), 'requests_used': budget.used}
                except BudgetExceeded:
                    return {'status': 'request_budget', 'outcomes': dict(outcomes), 'requests_used': budget.used}
                except (TimeoutError, httpx.RequestError):
                    return {'status': 'read_incomplete', 'outcomes': dict(outcomes), 'requests_used': budget.used}
                photos.save(target, observed)
                outcomes[observed['state']] += 1
    finally:
        current_budget.reset(token)
    latest = photos.read(list(targets.values()), time.time())
    return {'status': 'audited', 'outcomes': dict(outcomes), 'requests_used': budget.used,
            'confirmed_working': len(working_category_photos(targets, latest)), 'observed_skus': len(row['ids'])}


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='Проверить фото из сохранённого раздела «Бристоля».')
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--pass-key', required=True)
    parser.add_argument('--limit', type=int, default=4, choices=range(1, 9), metavar='1..8')
    args = parser.parse_args()
    print(json.dumps(asyncio.run(audit(args.runtime, args.pass_key, args.limit)), ensure_ascii=False))
