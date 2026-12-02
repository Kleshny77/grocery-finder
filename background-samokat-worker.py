"""Native Samokat reads inside one isolated headless browser."""
import asyncio, contextlib, json, os, re, sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache
OUTPUT = sys.stdout

def send(value):
    OUTPUT.write(json.dumps(value,ensure_ascii=False)+'\n'); OUTPUT.flush()

async def main():
    os.umask(0o077)
    runtime = Path(__file__).resolve().parent / '.runtime'
    identity = runtime / 'background-samokat-options.json'
    if not identity.is_file():
        send({'ready':False,'error':'needs_setup'}); return
    options=json.loads(identity.read_text())
    options.update(headless=True,executable_path=sys.argv[1])
    options['env']={**os.environ,**options.get('env',{})}
    limit_firefox_cache(options)
    async with AsyncCamoufox(from_options=options,persistent_context=True,headless=True) as context:
        page=await context.new_page()
        for old in context.pages:
            if old!=page: await old.close()
        state,headers={},{}
        def request(req):
            if urlsplit(req.url).hostname=='api-web.samokat.ru':
                headers.update({k:v for k,v in req.headers.items() if k not in {'host','cookie','content-length','content-type'} and not k.startswith(('sec-','accept-encoding','connection'))})
        async def response(resp):
            p=urlsplit(resp.url)
            if p.hostname!='api-web.samokat.ru' or resp.status!=200:return
            if p.path=='/users/profile':
                data=await resp.json()
                state['addresses']=[{k:a.get(k) for k in ('city','street','house','lat','lon')} for a in data.get('addresses',[])]
            elif p.path=='/showcases/list':
                state['showcases']=await resp.json()
                state['coordinates']={k:v[0] for k,v in parse_qs(p.query).items() if k in {'lat','lon'}}
        page.on('request',request);page.on('response',response)
        await page.goto('https://samokat.ru/',wait_until='domcontentloaded',timeout=30000)
        for _ in range(80):
            if state.get('showcases') and state.get('addresses'):break
            await asyncio.sleep(.25)
        if not state.get('showcases') or not state.get('addresses'):
            send({'ready':False,'error':'missing_selected_address'});return
        send({'ready':True})
        while True:
            line=await asyncio.to_thread(sys.stdin.readline)
            if not line:break
            cmd=json.loads(line)
            if cmd.get('close'):break
            if cmd.get('action')=='context':
                send({'status':200,'data':state});continue
            showcase=str(cmd.get('showcase',''))
            if showcase not in {x.get('showcaseId') for x in state['showcases']}:
                send({'error':'wrong_showcase'});continue
            if cmd.get('action')=='search' and isinstance(cmd.get('query'),str) and 2<=len(cmd['query'])<=150:
                result=await page.evaluate('''async ({headers,query,showcase}) => {
                  const r=await fetch('https://api-web.samokat.ru/search/products',{
                    method:'POST',credentials:'include',headers:{...headers,'content-type':'application/json'},
                    body:JSON.stringify({query,showcaseIds:[showcase]}),signal:AbortSignal.timeout(15000)});
                  return {status:r.status,data:await r.json()};
                }''',{'headers':headers,'query':cmd['query'],'showcase':showcase})
                send(result)
            elif cmd.get('action')=='label' and re.fullmatch(r'[a-z0-9-]{1,250}',cmd.get('slug','')):
                await page.goto('https://samokat.ru/product/'+cmd['slug'],wait_until='domcontentloaded',timeout=20000)
                label=page.get_by_text(re.compile(r'^В 100 (?:граммах|миллилитрах)$')).first
                try:
                    await label.wait_for(timeout=7000);text=await label.inner_text()
                except Exception:text=''
                send({'status':200,'data':{'label':text,'url':page.url}})
            else:send({'error':'unsupported_read_route'})
        await context.close()

with contextlib.redirect_stdout(sys.stderr):
    try:asyncio.run(main())
    except Exception as error:send({'ready':False,'error':'worker_failed','type':type(error).__name__})
