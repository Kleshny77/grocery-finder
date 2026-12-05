"""Windowless, read-only Fresh Composer transport using a private local session."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, quote, urlsplit

from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache

OUTPUT = sys.stdout
BASE = 'https://www.ozon.ru'
HOME = '/category/supermarket-25000/?miniapp=supermarket'


def send(value):
    OUTPUT.write(json.dumps(value, ensure_ascii=False) + '\n')
    OUTPUT.flush()


def allowed(path):
    url = urlsplit(path)
    params = parse_qs(url.query)
    return (not url.scheme and not url.netloc and not url.fragment
            and params.get('miniapp') == ['supermarket']
            and set(params) <= {'miniapp', 'text', 'page'}
            and bool(re.fullmatch(r'/category/supermarket-25000/|/product/[0-9]+/|/product/[0-9]+/reviews/', url.path)))


async def composer(page, path):
    return await page.evaluate('''async path => {
      const r=await fetch(path,{method:'GET',credentials:'include',cache:'no-store',
        headers:{Accept:'application/json'},signal:AbortSignal.timeout(15000)});
      let data=null;try{data=await r.json()}catch{};
      return {status:r.status,data};
    }''', '/api/composer-api.bx/page/json/v2?url=' + quote(path, safe=''))


async def main():
    os.umask(0o077)
    runtime = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else Path(__file__).resolve().parent / '.runtime'
    identity = runtime / 'background-ozon-options.json'
    if not identity.is_file():
        send({'ready': False, 'error': 'needs_setup'})
        return
    options = json.loads(identity.read_text())
    options.update(headless=True, executable_path=sys.argv[1])
    options['env'] = {**os.environ, **options.get('env', {})}
    limit_firefox_cache(options)
    async with AsyncCamoufox(from_options=options, persistent_context=True, headless=True) as context:
        page = await context.new_page()
        for previous in context.pages:
            if previous != page:
                await previous.close()
        navigation = await page.goto(BASE + HOME, wait_until='domcontentloaded', timeout=30000)
        # The site's ordinary automatic challenge may reload once. No CAPTCHA clicks.
        ready = False
        for _ in range(12):
            if await page.locator('input[placeholder="Найти с быстрой доставкой"]').count():
                ready = True
                break
            body = await page.locator('body').inner_text(timeout=3000)
            if re.search(r'введите символы|подтвердите.*не робот|я не робот', body, re.I):
                send({'ready': False, 'error': 'captcha'})
                return
            await asyncio.sleep(1)
        if not ready:
            status = navigation.status if navigation else None
            if status in {401, 403, 429} or urlsplit(page.url).netloc != urlsplit(BASE).netloc:
                send({'ready': False, 'error': 'access_blocked', 'http_status': status})
                return
            # A change in the search placeholder must not block a working API.
            # Use only the normal read endpoint after an unchallenged Fresh page.
            location = urlsplit(page.url)
            if location.path != urlsplit(HOME).path:
                send({'ready': False, 'error': 'catalog_layout_unverified', 'http_status': status})
                return
            probe = await composer(page, HOME)
            payload = probe.get('data')
            if probe.get('status') != 200 or not isinstance(payload, dict) or not payload.get('widgetStates'):
                send({'ready': False, 'error': 'access_blocked' if probe.get('status') in {401, 403, 429}
                      else 'catalog_layout_unverified', 'http_status': probe.get('status')})
                return
        send({'ready': True})
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            request = json.loads(line)
            if request.get('close'):
                break
            path = request.get('path', '')
            if not allowed(path):
                send({'error': 'unsupported_read_route'})
                continue
            try:
                send(await composer(page, path))
            except Exception:
                send({'error': 'read_failed'})
        await context.close()


with contextlib.redirect_stdout(sys.stderr):
    try:
        asyncio.run(main())
    except Exception:
        send({'ready': False, 'error': 'worker_failed'})
