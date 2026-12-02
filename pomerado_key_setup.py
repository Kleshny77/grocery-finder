"""One-use, loopback-only OpenAI key entry. Never logs submitted values."""
import html
import json
import os
from pathlib import Path
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / ".runtime" / "pomerado"
KEY_FILE = PRIVATE / "openai-api-key"
PORT = 8853
ORIGIN = f"http://127.0.0.1:{PORT}"


def main():
    PRIVATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    PRIVATE.chmod(0o700)
    nonce = secrets.token_urlsafe(32)
    route = f"/setup/{nonce}"
    # Keep an already shared local link usable if this helper is restarted.
    link_file = PRIVATE / "setup-url"
    if link_file.is_file():
        old = link_file.read_text().removeprefix(ORIGIN + "/setup/")
        if len(old) == 43 and all(c.isalnum() or c in "_-" for c in old):
            route = f"/setup/{old}"
    state = {"saved": False, "finished": False}
    form_token = secrets.token_urlsafe(32)
    save_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body, kind="text/html; charset=utf-8"):
            payload = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

        def allowed(self):
            return self.headers.get("Host") == f"127.0.0.1:{PORT}"

        def do_GET(self):
            if not self.allowed() or self.path != route:
                self.reply(404, "Страница не найдена")
                return
            if state["saved"]:
                self.reply(200, "<meta charset=utf-8><h2>Ключ сохранён на этом Mac.</h2><p>Можно закрыть вкладку и написать в чате «готово».</p>")
                return
            self.reply(200, f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Ключ для Pomerado</title><style>body{{font:18px system-ui;max-width:600px;margin:9vh auto;padding:24px;line-height:1.5;color:#182433}}input,button{{box-sizing:border-box;font:inherit;padding:12px;width:100%;margin:10px 0}}button{{cursor:pointer;background:#176a45;color:white;border:0;border-radius:8px}}small{{color:#52606d}}</style><h1>Подключить Pomerado</h1><p>Введи OpenAI API-ключ. Он сохранится в закрытой папке сервиса на этом Mac и будет использоваться для создания подключений.</p><form method="post" action="{html.escape(route)}" autocomplete="off"><input type="hidden" name="csrf_token" value="{form_token}"><label>OpenAI API-ключ<input type="password" name="api_key" required autocomplete="off" spellcheck="false" minlength="20" maxlength="1024"></label><button>Сохранить ключ локально</button></form><small>Ключ не попадает в чат, исходники или архив проекта. Пока здесь ничего не списывается: эта страница только сохраняет ключ.</small></html>''')

        def do_POST(self):
            # Some browsers omit/obscure Origin with a no-referrer page. A
            # one-use form token still proves this is our local form. Explicit
            # foreign origins remain refused; never rely on Origin alone.
            origin = self.headers.get("Origin")
            if not self.allowed() or self.path != route or origin not in (ORIGIN, None, "null"):
                self.reply(403, "Обнови локальную страницу и попробуй снова.")
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise ValueError()
                values = parse_qs(self.rfile.read(size).decode("utf-8"), strict_parsing=True)
                if not secrets.compare_digest(values.get("csrf_token", [""])[0], form_token):
                    self.reply(403, "Форма устарела. Открой локальную ссылку заново и повтори ввод.")
                    return
                key = values.get("api_key", [""])[0].strip()
                if not key.startswith("sk-") or not 20 <= len(key) <= 1024 or not key.isascii() or any(c.isspace() for c in key):
                    raise ValueError()
            except (ValueError, UnicodeError):
                self.reply(400, "Некорректный формат OpenAI API-ключа. Вернись назад и попробуй ещё раз.")
                return
            with save_lock:
                if state["saved"]:
                    self.reply(409, "Ключ уже сохранён. Можно закрыть вкладку.")
                    return
                temp = PRIVATE / (".key-" + secrets.token_hex(8))
                try:
                    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
                        out.write(key)
                    os.replace(temp, KEY_FILE)
                finally:
                    temp.unlink(missing_ok=True)
                state["saved"] = True
            self.reply(200, "<meta charset=utf-8><h2>Ключ сохранён на этом Mac.</h2><p>Можно закрыть вкладку и написать в чате «готово».</p>")
            print(json.dumps({"key_saved": True}), flush=True)
            state["finished"] = True

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.timeout = 1
    url = ORIGIN + route
    (PRIVATE / "setup-url").write_text(url)
    (PRIVATE / "setup-url").chmod(0o600)
    print(json.dumps({"setup_url": url}), flush=True)
    import time
    expires = time.monotonic() + 900
    while time.monotonic() < expires and not state["finished"]:
        server.handle_request()
    server.server_close()


if __name__ == "__main__":
    main()
