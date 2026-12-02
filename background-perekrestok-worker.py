"""Isolated anonymous catalog transport. No visible windows or shopping writes."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import sys
from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache

OUTPUT = sys.stdout
BASE = 'https://www.perekrestok.ru/api/customer/1.4.1.0/'

def send(data):
    OUTPUT.write(json.dumps(data, ensure_ascii=False)+'\n'); OUTPUT.flush()

async def main():
    os.umask(0o077)
    runtime=Path(__file__).resolve().parent/'.runtime'
    options=json.loads((runtime/'background-x5-options.json').read_text())
    options.update(headless=True,executable_path=sys.argv[1],
        user_data_dir=str(runtime/'profiles/perekrestok-background'))
    options['env']={**os.environ,**options.get('env',{})}
    limit_firefox_cache(options)
    async with AsyncCamoufox(from_options=options,persistent_context=True,headless=True) as context:
        page=await context.new_page();headers={};warmed=asyncio.Event();seen_status=[]
        for other in context.pages:
            if other!=page:await other.close()
        def capture(request):
            if request.url.startswith(BASE):
                headers.update({k:v for k,v in request.headers.items() if k in {'auth','x-device-id'}})
        def seen(response):
            if response.url.startswith(BASE):
                seen_status.append(response.status)
                if response.status==200:warmed.set()
        page.on('request',capture);page.on('response',seen)
        navigation=await page.goto('https://www.perekrestok.ru/',wait_until='domcontentloaded',timeout=30000)
        for _ in range(20):
            if warmed.is_set() and headers.get('auth'):break
            await asyncio.sleep(1)
        if not warmed.is_set() or not headers.get('auth'):
            status=navigation.status if navigation else None
            blocked=status in {401,403,429} or any(s in {401,403,429} for s in seen_status)
            send({'ready':False,'error':'access_blocked' if blocked else 'bootstrap_incomplete',
                'navigation_status':status,'bootstrap_status':seen_status[-8:]});return
        send({'ready':True})
        while True:
            line=await asyncio.to_thread(sys.stdin.readline)
            if not line:break
            request=json.loads(line)
            if request.get('close'):break
            route=request.get('route','');method=request.get('method','GET');body=request.get('body')
            allowed=(method=='GET' and re.fullmatch(r'(?:shop/(?:points|[0-9]+)|user/current)',route) or
                method=='PUT' and re.fullmatch(r'delivery/mode/pickup/[0-9]+',route) or
                method=='POST' and route=='catalog/product/feed' and isinstance(body,dict))
            if not allowed:send({'error':'unsupported_catalog_route'});continue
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
