"""One-time local CAPTCHA form. No visible browser launches, credentials or paid calls."""
import base64,json,os,secrets,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
import httpx
ROOT=Path(__file__).resolve().parent;RUNTIME=ROOT/'.runtime';BASE='https://xn--80akiai2b0bl4e.xn--p1ai'
PORT=8858;TOKEN=secrets.token_urlsafe(24);ROUTE='/setup/'+TOKEN
LOCK=threading.Lock();CHALLENGE={};os.umask(0o077)

def client():
 jar=httpx.Cookies();p=RUNTIME/'yarche-session.json'
 if p.exists():
  for row in json.loads(p.read_text()):jar.set(row['name'],row['value'],domain=row['domain'],path=row['path'])
 return httpx.Client(base_url=BASE,cookies=jar,timeout=15,follow_redirects=True,headers={'Accept':'application/json','Referer':BASE+'/moskva/','User-Agent':'Mozilla/5.0'})

def save(c):
 p=RUNTIME/'yarche-session.json';p.write_text(json.dumps([{'name':x.name,'value':x.value,'domain':x.domain,'path':x.path} for x in c.cookies.jar]));p.chmod(0o600)

HTML='''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Подключение Ярче</title><style>body{font:18px system-ui;margin:40px auto;max-width:650px;padding:0 20px;color:#173d2c}input,button{font:inherit;padding:12px;margin:8px 8px 8px 0}button{cursor:pointer}img{width:min(100%,600px);image-rendering:auto}#status{white-space:pre-wrap}</style><h1>Подключение «Ярче»</h1><p>Магазин: Москва, Амурская, 2А к2.</p><p>Введите крупные символы с картинки. Если они неразборчивы, обновите картинку. Это проверка сайта «Ярче»; пароли и телефон не нужны.</p><img id="captcha" alt="Проверка сайта Ярче"><form><input id="answer" autocomplete="off" placeholder="Символы с картинки" maxlength="20" required><button>Проверить</button><button type="button" id="refresh">Другая картинка</button></form><p id="status"></p><script>
const status=document.querySelector('#status');async function api(action,body){const r=await fetch(location.pathname+'/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});return r.json()}
async function refresh(){status.textContent='Загружаю…';const d=await api('captcha');if(d.image){document.querySelector('#captcha').src=d.image;status.textContent='';document.querySelector('#answer').value=''}else status.textContent=d.message}
document.querySelector('#refresh').onclick=refresh;document.querySelector('form').onsubmit=async e=>{e.preventDefault();status.textContent='Проверяю и читаю каталог…';try{const d=await api('validate',{answer:document.querySelector('#answer').value});status.textContent=d.message;if(d.ok){document.querySelector('form').hidden=true;document.querySelector('#captcha').hidden=true}}catch{status.textContent='Нет ответа. Попробуйте ещё раз.'}};refresh();</script></html>'''

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def respond(self,status,data,html=False):
  body=data.encode() if html else json.dumps(data,ensure_ascii=False).encode()
  self.send_response(status);self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
 def do_GET(self):
  if self.headers.get('Host')!=f'127.0.0.1:{PORT}' or self.path!=ROUTE:return self.respond(404,{'message':'Страница не найдена'})
  self.respond(200,HTML,True)
 def do_POST(self):
  if self.headers.get('Host')!=f'127.0.0.1:{PORT}' or self.headers.get('Origin')!=f'http://127.0.0.1:{PORT}' or self.path not in {ROUTE+'/captcha',ROUTE+'/validate'}:return self.respond(403,{'message':'Откройте локальную страницу подключения.'})
  try:
   length=int(self.headers.get('Content-Length','0'))
   if not 0<length<1024:raise ValueError()
   payload=json.loads(self.rfile.read(length))
   with LOCK,client() as c:
    if self.path.endswith('/captcha'):
     d=c.get('/get_captcha').json();CHALLENGE.clear();CHALLENGE.update(d);save(c);return self.respond(200,{'image':d['img64']})
    guess=str(payload.get('answer','')).strip()
    if not CHALLENGE.get('key') or not 1<=len(guess)<=20:return self.respond(400,{'message':'Введите символы с картинки.'})
    d=c.get('/validate_captcha/'+str(CHALLENGE['key'])+'/'+quote(guess,safe='')).json();save(c)
    if not d.get('is_valid'):return self.respond(200,{'ok':False,'message':'Сайт не принял ответ. Попробуйте другую картинку.'})
    c.get('/set_shop/2789/').raise_for_status();shop=c.get('/get_shop/').json();data=c.get('/get_discounts/alldiscount/day/2789/0/24/').json();save(c)
    ok=str(shop.get('id'))=='2789' and isinstance(data.get('discounts'),list) and not data.get('captcha_required')
    (RUNTIME/'yarche-setup-result.json').write_text(json.dumps({'ok':ok,'shop':shop,'catalog':data},ensure_ascii=False))
    return self.respond(200,{'ok':ok,'message':'Готово! Доступ сохранён на Mac, прямой каталог прочитан. Можно вернуться в чат.' if ok else 'Ответ принят, но каталог пока не открылся. Вернитесь в чат.'})
  except Exception:self.respond(502,{'message':'Сайт сейчас не ответил. Попробуйте чуть позже.'})

if __name__=='__main__':
 url=f'http://127.0.0.1:{PORT}'+ROUTE
 (RUNTIME/'yarche-setup-url.txt').write_text(url);print(url,flush=True)
 ThreadingHTTPServer(('127.0.0.1',PORT),Handler).serve_forever()
