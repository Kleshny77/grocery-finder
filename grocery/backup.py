"""Private backups of the local grocery state, with isolated restore verification."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile


DATABASES = frozenset({
    'catalog-progress', 'catalog-queue', 'cursor-jobs', 'deal-watch',
    'field-feedback', 'fallback-jobs', 'item-review-jobs', 'price-history',
    'product-jobs', 'promotion-jobs', 'receipt-checks', 'search-jobs',
    'shopping-jobs', 'shopping', 'wishlist-jobs', 'wishlist',
})
STATE_FILES = frozenset({'background-maintenance.json', 'coverage-observations.json'})
CORE = frozenset({'catalog-queue', 'deal-watch', 'price-history', 'wishlist'})
QUERIES = {
    'catalog-queue': {'cursors': 'SELECT count(*) FROM cursors',
                      'unfinished': "SELECT count(*) FROM cursors WHERE json_extract(data,'$.status')<>'complete' OR json_array_length(data,'$.unresolved_ids')>0"},
    'deal-watch': {'unread': 'SELECT count(*) FROM outbox WHERE acknowledged_at IS NULL'},
    'price-history': {'prices': 'SELECT count(*) FROM prices'},
    'wishlist': {'products': 'SELECT count(*) FROM products',
                 'wanted': "SELECT count(*) FROM products WHERE json_extract(data,'$.disposition')='wishlist'"},
}


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def database_counts(path):
    with closing(readonly(path)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError(f'Проверка целостности не прошла для {path.name}.')
        return {key: db.execute(query).fetchone()[0] for key, query in QUERIES.get(path.stem, {}).items()}


def stage(destination, write):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(prefix='.grocery-', dir=destination.parent) as temp:
        staging = Path(temp) / 'data'
        staging.mkdir(mode=0o700)
        result = write(staging)
        destination.mkdir(mode=0o700)
        for path in staging.iterdir():
            path.rename(destination / path.name)
    return result


def backup(runtime, destination):
    files = sorted({f'{name}.sqlite3' for name in DATABASES} | STATE_FILES)
    if any(not (runtime / f'{name}.sqlite3').is_file() for name in CORE):
        raise ValueError('В рабочей папке отсутствует одна из основных баз.')

    def write(staging):
        manifest = {}
        for filename in files:
            source, copy = runtime / filename, staging / filename
            if not source.is_file() or source.is_symlink():
                continue
            counts = None
            if copy.suffix == '.sqlite3':
                with closing(readonly(source)) as db, closing(sqlite3.connect(copy)) as target:
                    db.backup(target)
                counts = database_counts(copy)
            else:
                shutil.copyfile(source, copy)
                json.loads(copy.read_text())
            copy.chmod(0o600)
            manifest[filename] = {'sha256': sha256(copy), 'counts': counts}
        record = staging / 'manifest.json'
        record.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
        record.chmod(0o600)
        return manifest

    return stage(destination, write)


def restore(bundle, destination):
    manifest = json.loads((bundle / 'manifest.json').read_text())
    allowed = {f'{name}.sqlite3' for name in DATABASES} | STATE_FILES
    if not {f'{name}.sqlite3' for name in CORE} <= manifest.keys() or not manifest.keys() <= allowed:
        raise ValueError('Неверный список файлов резервной копии.')

    def write(staging):
        for filename, metadata in manifest.items():
            source, copy = bundle / filename, staging / filename
            if not source.is_file() or source.is_symlink():
                raise ValueError(f'В копии отсутствует обычный файл {filename}.')
            shutil.copyfile(source, copy)
            copy.chmod(0o600)
            if sha256(copy) != metadata['sha256']:
                raise ValueError(f'Контрольная сумма файла {filename} не совпадает.')
            if copy.suffix == '.sqlite3' and database_counts(copy) != metadata['counts']:
                raise ValueError(f'Счётчики файла {filename} не совпадают.')
        return manifest

    return stage(destination, write)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['backup', 'restore'])
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    result = (backup if args.action == 'backup' else restore)(args.source, args.destination)
    print(json.dumps({name: row['counts'] for name, row in result.items() if row['counts']},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
