"""Isolated anonymous catalog transport. No visible windows or shopping writes."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache
from grocery.perekrestok_routes import SITE_ORIGIN, allowed_route, customer_api_version, worker_runtime

OUTPUT = sys.stdout
BASE = SITE_ORIGIN + '/api/customer/1.4.1.0/'

def send(data):
    OUTPUT.write(json.dumps(data, ensure_ascii=False)+'\n'); OUTPUT.flush()

async def main():
    os.umask(0o077)
    runtime=worker_runtime(sys.argv, Path(__file__).resolve().parent/'.runtime')
    options=json.loads((runtime/'background-x5-options.json').read_text())
    options.update(headless=True,executable_path=sys.argv[1],
        user_data_dir=str(runtime/'profiles/perekrestok-background'))
    options['env']={**os.environ,**options.get('env',{})}
    limit_firefox_cache(options)
    async with AsyncCamoufox(from_options=options,persistent_context=True,headless=True) as context:
        page=await context.new_page();headers={};warmed=asyncio.Event();seen_status=[]
        trace = dict(api_requests=0, api_responses=0, script_responses=0, script_failures=0,
                     request_failures=0, page_errors=0)
        versions = set()
        for other in context.pages:
            if other!=page:await other.close()
        def capture(request):
            if len(versions) < 8 and (version := customer_api_version(request.url)):
                versions.add(version)
            if request.url.startswith(BASE):
                trace['api_requests'] += 1
                headers.update({k:v for k,v in request.headers.items() if k in {'auth','x-device-id'}})
        def seen(response):
            if response.url.startswith(BASE):
                trace['api_responses'] += 1
                seen_status.append(response.status)
                if response.status==200:warmed.set()
            if response.request.resource_type == 'script':
                trace['script_responses'] += 1
                trace['script_failures'] += int(response.status >= 400)
        def request_failed(request):
            trace['request_failures'] += 1
            trace['script_failures'] += int(request.resource_type == 'script')
        def page_error(_error):
            trace['page_errors'] += 1
        page.on('request',capture);page.on('response',seen)
        page.on('requestfailed',request_failed);page.on('pageerror',page_error)
        navigation=await page.goto(SITE_ORIGIN+'/',wait_until='domcontentloaded',timeout=30000)
        for _ in range(20):
            if warmed.is_set() and headers.get('auth'):break
            await asyncio.sleep(1)
        if not warmed.is_set() or not headers.get('auth'):
            status=navigation.status if navigation else None
            blocked=status in {401,403,429} or any(s in {401,403,429} for s in seen_status)
            trace.update(customer_api_versions=sorted(versions),auth_present=bool(headers.get('auth')),
                         same_origin=page.url.startswith(SITE_ORIGIN+'/'))
            send({'ready':False,'error':'access_blocked' if blocked else 'bootstrap_incomplete',
                'navigation_status':status,'bootstrap_status':seen_status[-8:],'trace':trace});return
        page.remove_listener('requestfailed',request_failed)
        page.remove_listener('pageerror',page_error)
        send({'ready':True})
        while True:
            line=await asyncio.to_thread(sys.stdin.readline)
            if not line:break
            request=json.loads(line)
            if request.get('close'):break
            route=request.get('route','');method=request.get('method','GET');body=request.get('body')
            if not allowed_route(route,method,body):send({'error':'unsupported_catalog_route'});continue
            try:
                result=await page.evaluate('''async({url,method,body,headers})=>{
                    const r=await fetch(url,{method,body:body?JSON.stringify(body):undefined,
                      headers:{...headers,'content-type':'application/json'},credentials:'include',
                      cache:'no-store',signal:AbortSignal.timeout(12000)});
                    let data=null;try{data=await r.json()}catch{};
                    return {status:r.status,data};
                }''',dict(url=BASE+route,method=method,body=body,headers=headers))
                if route=='user/current' and isinstance(result.get('data'),dict):
                    # Only the selected catalog leaves the anonymous worker.
                    result['data']={'content':(result['data'].get('content') or {}).get('deliveryMode')}
                send(result)
            except Exception:send({'error':'read_failed'})

with contextlib.redirect_stdout(sys.stderr):
    try:asyncio.run(main())
    except Exception:send({'ready':False,'error':'worker_failed'})
