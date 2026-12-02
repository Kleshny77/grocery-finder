"""Bounded anonymous Lenta catalog session; no account, cart or order actions."""
import asyncio, contextlib, json, os, sys
from pathlib import Path
from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache
OUTPUT=sys.stdout

def send(data):
    OUTPUT.write(json.dumps(data,ensure_ascii=False)+'\n');OUTPUT.flush()

async def main():
    os.umask(0o077)
    runtime=Path(__file__).resolve().parent/'.runtime'
    options=json.loads((runtime/'background-lenta-options.json').read_text())
    options.update(headless=True,executable_path=sys.argv[1])
    options['env']={**os.environ,**options.get('env',{})}
    limit_firefox_cache(options)
    async with AsyncCamoufox(from_options=options,persistent_context=True,headless=True) as context:
        page=await context.new_page()
        for old in context.pages:
            if old!=page:await old.close()
        await page.goto('https://lenta.com/',wait_until='domcontentloaded',timeout=30000)
        await page.get_by_text('Каталог',exact=True).first.wait_for(timeout=12000)
        # Wait for the site's own anonymous session bootstrap, never log its values.
        for _ in range(15):
            cookies={c['name']:c['value'] for c in await context.cookies('https://lenta.com')}
            if cookies.get('Utk_SessionToken'):break
            await asyncio.sleep(.3)
        if not cookies.get('Utk_SessionToken'):
            send({'ready':False,'error':'missing_guest_session'});return
        headers={'content-type':'application/json','accept':'application/json','client':'angular_web_0.0.2',
            'x-retail-brand':'lo','x-platform':'omniweb','x-delivery-mode':'pickup','x-device-os':'Web',
            'x-device-web-platform':'desktop_web','x-domain':cookies.get('App_Cache_CitySlug','moscow'),
            'deviceid':cookies.get('Utk_DvcGuid',''),'x-device-id':cookies.get('Utk_DvcGuid',''),
            'sessiontoken':cookies['Utk_SessionToken'],'x-user-session-id':cookies.get('UserSessionId','')}
        async def post(path,body):
            return await page.evaluate('''async ({path,headers,body})=>{
                const c=new AbortController(),timer=setTimeout(()=>c.abort(),18000);
                try{const r=await fetch(path,{method:'POST',headers,body:JSON.stringify(body),signal:c.signal});
                    return {status:r.status,data:r.ok?await r.json():null};}
                catch{return {status:0,data:null}}finally{clearTimeout(timer)}
            }''',{'path':path,'headers':headers,'body':body})
        send({'ready':True})
        while True:
            line=await asyncio.to_thread(sys.stdin.readline)
            if not line:break
            command=json.loads(line)
            if command.get('close'):break
            kind=command.get('action')
            if kind=='stores':
                result=await post('/api-gateway/v1/stores/pickup/search',{})
            elif kind=='select' and str(command.get('store_id','')).isdigit():
                result=await post('/api-gateway/v1/delivery/mode/set',{'type':'pickup','storeId':int(command['store_id'])})
                data=result.get('data') or {}
                if data.get('sessionToken'):headers['sessiontoken']=data['sessionToken']
                result['data']={k:data.get(k) for k in ('storeId','type')}
            elif kind=='search' and isinstance(command.get('query'),str):
                result=await post('/api-gateway/v1/catalog/items',{'query':command['query'][:160],
                    'filters':{'checkbox':[],'multicheckbox':[],'range':[]},
                    'limit':min(max(int(command.get('limit',12)),1),40),
                    'offset':min(max(int(command.get('offset',0)),0),1000),
                    'sort':{'type':'popular','order':'desc'}})
            else:result={'status':400,'data':None}
            send(result)

with contextlib.redirect_stdout(sys.stderr):
    try:asyncio.run(main())
    except Exception as error:send({'ready':False,'error':'worker_failed','type':type(error).__name__})
