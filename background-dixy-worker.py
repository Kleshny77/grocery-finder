"""Anonymous, windowless native catalog transport. No account/cart/order calls."""
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from playwright.async_api import async_playwright

from grocery.browser_cache import DISK_CACHE_BYTES

OUTPUT = sys.stdout


def send(value):
    OUTPUT.write(json.dumps(value, ensure_ascii=False) + '\n')
    OUTPUT.flush()


async def main():
    os.umask(0o077)
    runtime = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else Path(__file__).resolve().parent / '.runtime'
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(runtime / 'profiles/dixy-chromium-background'),
            executable_path=sys.argv[1], headless=True,
            args=['--disable-extensions', '--no-first-run', f'--disk-cache-size={DISK_CACHE_BYTES}'])
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            # Map widgets/third-party scripts can stall DOMContentLoaded even
            # while the same-origin catalog API is usable. Readiness is the
            # validated directory response, never the decorative page state.
            await page.goto('https://dixy.ru/shop-map/', wait_until='commit', timeout=15000)
            await asyncio.sleep(5)

            async def request(path, body=None):
                return await page.evaluate('''async ({path,body})=>{
                    const c=new AbortController(), t=setTimeout(()=>c.abort(),16000);
                    try {
                        const r=await fetch(path,{method:body?'POST':'GET',
                            body:body?new URLSearchParams(body):undefined,
                            cache:'no-store',signal:c.signal});
                        const text=await r.text(); let data=null;
                        try {data=JSON.parse(text)} catch {}
                        return {status:r.status,data};
                    } catch {return {status:0,data:null}} finally {clearTimeout(t)}
                }''', {'path': path, 'body': body})

            raw = await request('/ajax/stores-json.php')
            if raw['status'] != 200 or not isinstance(raw['data'], list):
                send({'ready': False, 'error': 'catalog_layout_unverified' if raw['status'] == 200 else 'access_check',
                      'http_status': raw['status']})
                return
            stores = {str(s['id']): s for s in raw['data'] if isinstance(s, dict) and s.get('id')}
            selected = None
            send({'ready': True})
            while True:
                line = await asyncio.to_thread(sys.stdin.readline)
                if not line:
                    break
                command = json.loads(line)
                if command.get('close'):
                    break
                kind = command.get('action')
                if kind == 'stores':
                    result = {'status': 200, 'data': {'items': list(stores.values())}}
                elif kind == 'select' and str(command.get('store_id')) in stores:
                    selected = None
                    store = stores[str(command['store_id'])]
                    result = await request('/ajax/ajax.php', {
                        'action': 'saveStore', 'isDelivery': 'false', 'store_id': str(store['id']),
                        'coords': ','.join(map(str, store['geometry']['coordinates'])),
                        'address': store['properties']['balloonContentBody']})
                    # Selection is not evidence by itself: the reader validates
                    # the independent canonical storeAddress on every product.
                    if result['status'] == 200:
                        selected = str(store['id'])
                        result['data'] = {'selection_sent': True}
                elif kind == 'search' and selected and isinstance(command.get('query'), str):
                    from urllib.parse import urlencode
                    result = await request('/ajax/json.php?' + urlencode({
                        'block': 'quickSearch', 'searchQuery': command['query'][:160]}))
                else:
                    result = {'status': 0, 'data': None, 'error': 'command_rejected'}
                send(result)
        finally:
            await context.close()


with contextlib.redirect_stdout(sys.stderr):
    try:
        asyncio.run(main())
    except Exception as error:
        send({'ready': False, 'error': 'worker_failed', 'type': type(error).__name__})
