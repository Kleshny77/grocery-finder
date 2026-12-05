"""Reject accidental staging of private coverage inputs and detailed reports."""
import json
from pathlib import PurePosixPath
import subprocess
import sys


PRIVATE_DIRECTORIES = {'.runtime', 'evidence', 'deep-coverage-evidence', 'profiles'}
RAW_EVIDENCE_FILES = {
    'primary-final-manifest.json', 'secondary-final-manifest.json', 'final-sku-traces.json',
    'basket-two-branch-crosscheck.json', 'baseline-v1.json',
}
LOCAL_REPORT_SECTIONS = {'### Журнал поиска и снимков', '## Входные файлы и SHA-256'}
PRIVATE_FIXTURE_FIELDS = {
    'authorization', 'cookie', 'cookies', 'setcookie', 'accesstoken', 'refreshtoken', 'sessiontoken',
    'receiptid', 'fiscaldocumentnumber', 'fiscaldrivenumber', 'kktregid',
    'accountid', 'customerid', 'userid', 'phone', 'email', 'useraddress', 'deliveryaddress',
}


def rejected_path(path):
    parts = PurePosixPath(path).parts
    filename = parts[-1]
    if PRIVATE_DIRECTORIES.intersection(parts[:-1]) or filename in RAW_EVIDENCE_FILES:
        return True
    if filename.endswith(('.sqlite', '.sqlite3', '.db', '.pem', '.key', '.log', '-wal', '-shm')):
        return True
    if filename == '.env' or (filename.startswith('.env.') and filename != '.env.example'):
        return True
    return parts[:2] == ('docs', 'deep-coverage') and not filename.endswith('.md')


def git(*args):
    return subprocess.check_output(('git', *args))


def fixture_has_private_fields(data):
    if isinstance(data, dict):
        names = {''.join(char for char in key.lower() if char.isalnum()) for key in data}
        return bool(PRIVATE_FIXTURE_FIELDS.intersection(names)) or any(map(fixture_has_private_fields, data.values()))
    if isinstance(data, list):
        return any(map(fixture_has_private_fields, data))
    return False


def main():
    rejected = []
    for path in git('ls-files', '-z').decode().split('\0'):
        if not path:
            continue
        if rejected_path(path):
            rejected.append(path)
        elif path.startswith('docs/deep-coverage/'):
            lines = git('show', ':' + path).decode().splitlines()
            if LOCAL_REPORT_SECTIONS.intersection(lines):
                rejected.append(path)
        elif path.startswith('tests/fixtures/') and path.endswith('.json'):
            data = json.loads(git('show', ':' + path))
            if fixture_has_private_fields(data):
                rejected.append(path)
    if rejected:
        for path in rejected:
            print(f'Private catalog artifact: {path!r}', file=sys.stderr)
        return 1
    print('Catalog evidence check passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
