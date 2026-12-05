"""Isolated headless API transport. No accounts, CAPTCHA actions, or cart writes."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlencode, urlsplit
import httpx

from camoufox.async_api import AsyncCamoufox

from grocery.browser_cache import limit_firefox_cache
from camoufox.addons import DefaultAddons
from camoufox.utils import launch_options

OUTPUT = sys.stdout


def send(data):
    OUTPUT.write(json.dumps(data, ensure_ascii=False) + "\n")
    OUTPUT.flush()


async def main():
    os.umask(0o077)
    runtime = Path(sys.argv[2]).expanduser().resolve() if len(sys.argv)>2 else Path(__file__).resolve().parent / '.runtime'
    identity = runtime / 'background-x5-options.json'
    if identity.is_file():
        options = json.loads(identity.read_text())
    else:
        options = launch_options(executable_path=sys.argv[1], headless=True, locale="ru-RU", os="macos",
            ff_version=152, canvas_noise=False, exclude_addons=[DefaultAddons.UBO],
            user_data_dir=str(runtime / 'profiles/x5-background'))
        # Persist browser identity, never arbitrary inherited environment credentials.
        options['env'] = {k: v for k, v in options.get('env', {}).items() if k.startswith('CAMOU_CONFIG_')}
        identity.write_text(json.dumps(options, default=str))
        identity.chmod(0o600)
    options['user_data_dir'] = str(runtime / 'profiles/x5-background')
    options['headless'] = True
    options['executable_path'] = sys.argv[1]
    options['env'] = {**os.environ, **options.get('env', {})}
    limit_firefox_cache(options)
    async with AsyncCamoufox(from_options=options, persistent_context=True, headless=True) as context:
        page = await context.new_page()
        headers = {}
        warmed = asyncio.Event()
        responses = []

        def capture(request):
            if request.url.startswith("https://5d.5ka.ru/api/"):
                headers.update({k: v for k, v in request.headers.items()
                                if k in {"x-app-version", "x-platform", "x-device-id"}})

        page.on("request", capture)
        def response_seen(response):
            if response.url.startswith("https://5d.5ka.ru/api/"):
                responses.append({"path": response.url.split("?")[0].split("/api/")[-1], "status": response.status})
                if response.status == 200:
                    warmed.set()
        page.on("response", response_seen)
        navigation = await page.goto("https://5ka.ru/catalog/", wait_until="domcontentloaded", timeout=30000)
        navigation_status = navigation.status if navigation else None
        for _ in range(15):
            text = await page.locator("body").inner_text(timeout=3000)
            if re.search(r"капча|введите символы|подтвердите.*не робот|я не робот", text, re.I):
                send({"ready": False, "error": "captcha"})
                return
            if re.search(r"проверьте настройки интернета и vpn|поддержку на почту service_connect@x5\.ru", text, re.I):
                send({"ready": False, "error": "access_blocked", "http_status": navigation_status})
                return
            if urlsplit(page.url).path.rstrip("/") != "/catalog":
                send({"ready": False, "error": "access_blocked", "redirected_from_catalog": True})
                return
            if warmed.is_set() and all(k in headers for k in ("x-app-version", "x-platform", "x-device-id")):
                break
            await asyncio.sleep(1)
        if not all(k in headers for k in ("x-app-version", "x-platform", "x-device-id")):
            refused = next((r["status"] for r in reversed(responses) if r["status"] in {401,403,429}), None)
            send({"ready": False, "error": "access_blocked" if refused or navigation_status in {401,403,429}
                  else "catalog_layout_unverified", "http_status": refused or navigation_status,
                  "bootstrap_responses": responses[-6:]})
            return
        send({"ready": True, "bootstrap_responses": responses[-6:]})
        label_basis = None
        label_basis_checked = False
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            request = json.loads(line)
            if request.get("close"):
                break
            url = request.get("url", "")
            if not re.fullmatch(r"https://5d\.5ka\.ru/api/(?:cita/v1/stores/(?:map|[A-Za-z0-9]+)|catalog/v[23]/stores/[A-Za-z0-9]+/(?:search|products/[0-9]+))", url):
                send({"error": "unsupported_read_route"})
                continue
            query = request.get("params") or {}
            if "/catalog/" in url and query.get("mode") != "store":
                send({"error": "retail_mode_required"})
                continue
            url += "?" + urlencode(query)
            try:
                result = await page.evaluate("""async ({url,headers}) => {
                  const r=await fetch(url,{method:'GET',headers,credentials:'include',cache:'no-store',signal:AbortSignal.timeout(15000)});
                  let data=null;try{data=await r.json()}catch{};
                  return {status:r.status,data,retry_after:r.headers.get('Retry-After')};
                }""", {"url": url, "headers": headers})
                if '/products/' in url and result.get('status') == 200 and result.get('retry_after') is None:
                    if not label_basis_checked:
                        label_basis_checked = True
                        try:
                            script = await page.evaluate('''async () => {
                              const r=await fetch('/product/tvorog-krasnaya-tsena-obezzhirennyy-bzmzh-180g--3404089/',
                                {cache:'no-store',signal:AbortSignal.timeout(8000)});
                              if(!r.ok)return null;
                              const d=new DOMParser().parseFromString(await r.text(),'text/html');
                              return [...d.querySelectorAll('script[src]')].map(x=>x.src).find(x=>x.includes('/chunks/pages/product/')) || null;
                            }''')
                            if script and re.fullmatch(r'https://5ka-cdn\.x5static\.net/_next/static/chunks/pages/product/[A-Za-z0-9_%.-]+\.js', script):
                                async with httpx.AsyncClient(timeout=8) as client:
                                    response = await client.get(script)
                                if response.status_code == 200 and re.search(r'nutrients.{0,300}Пищевая ценность на 100 г', response.text):
                                    label_basis = {'basis':'100g','evidence_url':script}
                        except Exception:
                            pass
                    if label_basis:
                        result['published_label_basis'] = label_basis
                send(result)
            except Exception as error:
                send({"error": "read_failed", "type": type(error).__name__,
                      "network_error": "NetworkError" in str(error), "timed_out": "Timeout" in str(error)})
        await context.close()


with contextlib.redirect_stdout(sys.stderr):
    try:
        asyncio.run(main())
    except Exception:
        send({"ready": False, "error": "worker_failed"})
