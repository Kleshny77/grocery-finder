"""Use the site's own read API client inside an isolated headless session."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import sys

from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache
from camoufox.utils import get_env_vars

OUTPUT = sys.stdout
STARTUP_STAGE = None


def send(value):
    OUTPUT.write(json.dumps(value, ensure_ascii=False) + '\n')
    OUTPUT.flush()


def startup_stage(stage):
    global STARTUP_STAGE
    STARTUP_STAGE = stage
    send({'event':'startup_stage','stage':stage})


async def main():
    os.umask(0o077)
    runtime = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else Path(__file__).resolve().parent / '.runtime'
    identity = runtime / 'background-bristol-options.json'
    if not identity.is_file():
        send({'ready': False, 'error': 'needs_setup'})
        return
    options = json.loads(identity.read_text())
    options.update(headless=True, executable_path=sys.argv[1])
    chunks = sorted((int(k.rsplit('_', 1)[1]), v) for k, v in options['env'].items() if k.startswith('CAMOU_CONFIG_'))
    config = json.loads(''.join(value for _, value in chunks))
    config['allowMainWorld'] = True
    options['env'] = get_env_vars(config, 'mac', Path(sys.argv[1]))
    options['env'] = {**os.environ, **options.get('env', {})}
    limit_firefox_cache(options)
    startup_stage('browser_start')
    async with AsyncCamoufox(from_options=options, persistent_context=True, headless=True) as context:
        startup_stage('new_page')
        page = await context.new_page()
        for previous in context.pages:
            if previous != page:
                await previous.close()
        startup_stage('navigation')
        response = await page.goto('https://bristol.ru/', wait_until='domcontentloaded', timeout=30000)
        if response is not None and response.status >= 400:
            send({'ready':False,'error':'upstream_http','http_status':response.status,'failure_stage':STARTUP_STAGE})
            return
        startup_stage('layout')
        await page.locator('input[placeholder="Поиск по товарам"]:visible').first.wait_for(timeout=15000)
        startup_stage('client')
        ready = await page.evaluate('''mw:async () => {
          const deadline = Date.now() + 5000;
          do {
            const app = window.$nuxt || document.querySelector('#__nuxt')?.__vue__;
            if (app?.$axios && app?.$axiosConfigLocator?.demoApi?.baseURL === 'https://api.mobile.bristol.ru') {
              return true;
            }
            await new Promise(resolve => setTimeout(resolve, 200));
          } while (Date.now() < deadline);
          return false;
        }''')
        if not ready:
            send({'ready':False,'error':'catalog_layout_unverified','failure_stage':STARTUP_STAGE})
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
            if not re.fullmatch(r'/api/(?:v3/(?:shops/by_square|products|products/search|products/[0-9]+)|v2/(?:shops/[0-9]+|(?:promo|regular)/catalog/categories))', path):
                send({'error': 'unsupported_read_route'})
                continue
            try:
                result = await page.evaluate('''mw:async ({path,params}) => {
                  const app=window.$nuxt || document.querySelector('#__nuxt')?.__vue__;
                  const config=app.$axiosConfigLocator.demoApi;
                  if(config.baseURL!=='https://api.mobile.bristol.ru')return {error:'unexpected_api'};
                  try{
                    const r=await app.$axios.request({...config,method:'GET',url:path,
                      params:{...config.params,...params},timeout:15000});
                    return {status:r.status,data:r.data};
                  }catch(e){return {status:e.response?.status || 0,error:'read_failed'}}
                }''', {'path':path,'params':request.get('params') or {}})
                send(result)
            except Exception:
                send({'error': 'read_failed'})
        await context.close()


with contextlib.redirect_stdout(sys.stderr):
    try:
        asyncio.run(main())
    except Exception as error:
        send({'ready': False, 'error': 'worker_failed', 'type':type(error).__name__,
              'failure_stage':STARTUP_STAGE})
