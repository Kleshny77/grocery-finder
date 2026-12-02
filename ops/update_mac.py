"""Install a checked main-branch commit and preserve the local runtime."""
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import httpx

from grocery.proxy import ensure_server

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / '.runtime'
LABEL = 'local.grocery-finder.maintenance'
DOMAIN = f'gui/{os.getuid()}'
AGENT = f'{DOMAIN}/{LABEL}'
PLIST = Path.home() / 'Library' / 'LaunchAgents' / f'{LABEL}.plist'


def command(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def agent_registered():
    result = subprocess.run(['launchctl', 'print', AGENT], capture_output=True)
    return result.returncode == 0


@contextmanager
def exclusive(path):
    with path.open('a') as lock:
        until = time.monotonic() + 50
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise RuntimeError(f'Занята блокировка {path.name}.') from None
                time.sleep(.5)
        yield


def listening_pid():
    result = subprocess.run(['lsof','-nP','-t','-iTCP:8847','-sTCP:LISTEN'],capture_output=True,text=True)
    pids = {int(line) for line in result.stdout.split()}
    if not pids:
        return None
    if len(pids) != 1:
        raise RuntimeError('На порту 8847 обнаружено несколько процессов.')
    pid, = pids
    if ' -m grocery.server' not in command('ps', '-p', str(pid), '-o', 'command='):
        raise RuntimeError('Порт 8847 занят процессом, который не запущен через grocery.server.')
    return pid


def stop_server():
    pid = listening_pid()
    if pid is None:
        return
    os.kill(pid, signal.SIGTERM)
    until = time.monotonic() + 20
    while listening_pid() is not None:
        if time.monotonic() >= until:
            raise RuntimeError('Сервер не завершился в течение 20 секунд.')
        time.sleep(.25)


def snapshot(client):
    def read(path):
        return client.get(path).raise_for_status().json()
    rows = read('/api/wishlist?monitor=true')['items']
    return {
        'wishlist': sorted(row['key'] for row in rows if row['disposition']=='wishlist'),
        'cursors': sorted(row['id'] for row in read('/api/catalog-queue')['cursors']),
        'zones': read('/api/zones'),
    }


def wait_idle(client):
    until = time.monotonic() + 50
    while listening_pid() is not None:
        jobs = client.get('/api/background-status').raise_for_status().json()['running_jobs']
        if not any(jobs.values()):
            return
        if time.monotonic() >= until:
            raise RuntimeError('В каталоге ещё выполняется задание.')
        time.sleep(.5)


def checked_main():
    command('git', '-c', 'credential.helper=', '-c', 'credential.helper=!gh auth git-credential',
            'fetch', '--quiet', 'origin', 'main')
    target = command('git', 'rev-parse', 'origin/main')
    runs = json.loads(command('gh', 'run', 'list', '--workflow', 'checks.yml', '--limit', '100',
                              '--json', 'headSha,headBranch,event,status,conclusion'))
    if not any(
        run['headSha'] == target and run['headBranch'] == 'main' and run['event'] == 'push'
        and run['status'] == 'completed' and run['conclusion'] == 'success'
        for run in runs
    ):
        raise RuntimeError(f'Для {target[:8]} нет успешной проверки GitHub Actions.')
    return target


def update():
    if sys.platform != 'darwin':
        raise RuntimeError('Эта команда предназначена для macOS.')
    if command('git', 'branch', '--show-current') != 'main' or command('git', 'status', '--porcelain', '--untracked-files=no'):
        raise RuntimeError('Для обновления требуется чистая ветка main.')
    target = checked_main()
    previous = command('git', 'rev-parse', 'HEAD')
    if target == previous:
        ensure_server()
        print(f'Рабочая версия уже на {target[:8]}.')
        return
    command('git', 'merge-base', '--is-ancestor', previous, target)
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    registered = agent_registered()
    if registered and not PLIST.is_file():
        raise RuntimeError('Файл зарегистрированного LaunchAgent не найден.')
    with ExitStack() as stack, httpx.Client(base_url='http://127.0.0.1:8847',timeout=8,trust_env=False) as client:
        for name in ('deploy.lock','background-maintenance.lock','deal-watch.lock'):
            stack.enter_context(exclusive(RUNTIME / name))
        wait_idle(client)
        before = snapshot(client) if listening_pid() is not None else None
        if registered:
            command('launchctl', 'bootout', AGENT)
        try:
            stop_server()
            command('git', 'merge', '--ff-only', target)
            ensure_server()
            after = snapshot(client)
            if before is not None and before != after:
                raise RuntimeError('После запуска изменились зоны, отметки или список запросов очереди.')
        except Exception:
            if command('git', 'rev-parse', 'HEAD') != previous:
                stop_server()
                command('git', 'reset', '--keep', previous)
            if before is not None:
                ensure_server()
            raise
        finally:
            if registered:
                command('launchctl', 'bootstrap', DOMAIN, str(PLIST))
    print(f'Установлен {target[:8]}. Отметок {len(after["wishlist"])}, запросов в реестре {len(after["cursors"])}.')


if __name__ == '__main__':
    try:
        update()
    except (RuntimeError, OSError, subprocess.SubprocessError, httpx.HTTPError, ValueError) as error:
        raise SystemExit(f'Обновление остановлено. {error}') from None
