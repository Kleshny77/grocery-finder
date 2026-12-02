"""Read K&B search pages and the native product-data API in a private headless session."""
import asyncio, contextlib, json, os, sys
from pathlib import Path
from urllib.parse import quote, urlsplit, parse_qs
from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache
from camoufox.utils import get_env_vars

OUTPUT = sys.stdout
BASE = 'https://krasnoeibeloe.ru'


def send(value):
    OUTPUT.write(json.dumps(value, ensure_ascii=False) + '\n'); OUTPUT.flush()


async def state_ready(page):
    for _ in range(20):
        if await page.evaluate('mw:() => !!window.vxCommonStore?.state'):
            return True
        await asyncio.sleep(.5)
    return False


async def main():
    os.umask(0o077)
    runtime = Path(__file__).resolve().parent / '.runtime'
    identity = runtime / 'background-kb-options.json'
    if not identity.is_file():
        send({'ready':False,'error':'needs_setup'}); return
    options = json.loads(identity.read_text())
    chunks = sorted((int(k.rsplit('_',1)[1]),v) for k,v in options['env'].items() if k.startswith('CAMOU_CONFIG_'))
    config = json.loads(''.join(v for _,v in chunks)); config['allowMainWorld'] = True
    options.update(headless=True, executable_path=sys.argv[1])
    options['env'] = {**os.environ, **get_env_vars(config,'mac',Path(sys.argv[1]))}
    limit_firefox_cache(options)
    async with AsyncCamoufox(from_options=options,persistent_context=True,headless=True) as context:
        page = await context.new_page()
        for other in context.pages:
            if other != page: await other.close()
        async def price_request(route):
            # The page submits the entire search index (229 IDs for "кола"),
            # even though only a small list is visible. Allow only our bounded
            # read, removing its local routing marker before it leaves the Mac.
            if route.request.headers.get('x-grocery-catalog') == '1':
                headers=dict(route.request.headers);headers.pop('x-grocery-catalog',None)
                await route.continue_(headers=headers)
            else:
                await route.abort()
        await page.route('**/api/products/get-data/**',price_request)
        await page.goto(BASE + '/catalog/',wait_until='domcontentloaded',timeout=30000)
        if not await state_ready(page):
            send({'ready':False,'error':'access_blocked'}); return
        send({'ready':True})
        shops = {}
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line: break
            request = json.loads(line)
            if request.get('close'): break
            try:
                if request.get('action') == 'stores':
                    raw = await page.evaluate('''async () => {const r=await fetch('/api/cities/878/shops/',
                      {credentials:'include',cache:'no-store',signal:AbortSignal.timeout(12000)});
                      return {status:r.status,data:await r.json()}}''')
                    if raw['status'] != 200 or not isinstance(raw['data'],list):
                        send({'error':'store_list_failed'}); continue
                    shops = {str(s['id']):s for s in raw['data'] if s.get('cityId') == 878}
                    send({'status':200,'data':{'shops':list(shops.values())}}); continue
                query = request.get('query','')
                shop = shops.get(str(request.get('shop_id')))
                if request.get('action') != 'search' or not shop or not isinstance(query,str) or not 2 <= len(query) <= 150:
                    send({'error':'unsupported_read'}); continue
                current = await page.evaluate('mw:() => String(window.vxCommonStore.state.mainShop.id || "")')
                if current != str(shop['id']):
                    async with page.expect_navigation(wait_until='domcontentloaded',timeout=15000):
                        await page.evaluate('mw:shop => {setTimeout(()=>window.vxCommonStore.commit("setMainShop",shop),100);return true}',shop)
                if parse_qs(urlsplit(page.url).query).get('q') != [query]:
                    await page.goto(BASE + '/catalog/?q=' + quote(query,safe=''),wait_until='domcontentloaded',timeout=20000)
                if not await state_ready(page):
                    send({'error':'access_blocked'}); continue
                # Wait for Vue's initial product list. The explicit API read below
                # resolves prices and echoes the actual selected shop number per SKU.
                for _ in range(10):
                    if await page.evaluate('''mw:() => {
                      const ids=window.vxCommonStore.state.productsData.map(p=>String(p.product_id));
                      return [...document.querySelectorAll('.catalog_product_item')].some(e=>ids.includes(String(e.__vue__?.productId)));
                    }'''):break
                    await asyncio.sleep(.3)
                result = await page.evaluate('''mw:async () => {
                  const state=window.vxCommonStore.state;
                  const selected=state.mainShop;
                  const visible=[...document.querySelectorAll('.catalog_product_item')].map(e=>({
                    id:e.__vue__?.productId,name:e.querySelector('.product_row_name a')?.textContent,
                    amount:e.querySelector('.product_row_name p')?.textContent,
                    url:e.querySelector('.product_row_name a')?.getAttribute('href')})).filter(r=>r.id&&r.url?.startsWith('/catalog/'));
                  const rows=[...new Map(visible.map(r=>[String(r.id),r])).values()].slice(0,24);
                  const wanted=new Set(rows.map(r=>String(r.id)));
                  const ids=state.productsData.filter(p=>wanted.has(String(p.product_id))).map(p=>({product_id:p.product_id,xml_id:p.xml_id}));
                  const catalog={selected:{id:selected.id,shopNum:selected.shopNum,address:selected.address,cityId:selected.cityId},
                    requested_rows:ids.length,truncated:visible.length>rows.length};
                  if(!ids.length)return {status:200,data:{...catalog,products:[]}};
                  const form=new FormData();form.append('products',JSON.stringify(ids));
                  const response=await fetch('/api/products/get-data/',{method:'POST',body:form,
                    headers:{'x-grocery-catalog':'1'},
                    credentials:'include',cache:'no-store',signal:AbortSignal.timeout(12000)});
                  const data=await response.json();
                  if(response.status!==200)return {status:response.status,error:'price_http_error'};
                  if(!data || typeof data!=='object' || Array.isArray(data))return {status:200,data:{...catalog,products:[],price_error:'empty_product_data'}};
                  if(state.mainShop.id!==selected.id)return {error:'context_changed'};
                  return {status:response.status,data:{...catalog,
                    products:rows.map(r=>({...r,price:data[r.id]?.price,shopNum:data[r.id]?.shopNum}))}};
                }''')
                send(result)
            except Exception as error:
                print(type(error).__name__,str(error).splitlines()[0][:180],file=sys.stderr,flush=True)
                send({'error':'read_failed'})
        await context.close()


with contextlib.redirect_stdout(sys.stderr):
    try: asyncio.run(main())
    except Exception: send({'ready':False,'error':'worker_failed'})
