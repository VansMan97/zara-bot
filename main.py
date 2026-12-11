"""
Zara restock notifier -> Telegram.

Checks a Zara product page every few minutes and sends a Telegram message
when any size comes back in stock. Runs as a free Render "Web Service"
(a tiny web server keeps Render happy; the checker runs in the background).

Environment variables (set them in Render -> Environment):
  TELEGRAM_BOT_TOKEN      required - token from @BotFather
  TELEGRAM_CHAT_ID        your chat id (send /start to your bot to get it)
  PRODUCT_URL             optional - Zara product link (defaults to the ski jacket)
  CHECK_INTERVAL_SECONDS  optional - default 300 (5 minutes)
"""

import os
import time
import random
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("zara-bot")

PRODUCT_URL = os.environ.get(
    "PRODUCT_URL",
    "https://www.zara.com/pl/pl/kurtka-z-efektem-futra-heiq-xreflex--ski-collection-p03046220.html",
).strip()
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
INTERVAL = int(os.environ.get("CHECK_INTERVAL_SECONDS", "300"))

# Zara availability values that mean "you can buy it"
AVAILABLE = {"in_stock", "low_on_stock"}

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
    "Referer": "https://www.zara.com/pl/",
}

# Shared state (read by the web page and the /status command)
state = {
    "product_name": None,
    "sizes": {},          # {"S": "out_of_stock", ...}
    "last_check": None,
    "last_error": None,
}


# ---------------------------------------------------------------- Telegram

def tg_send(text, chat_id=None):
    chat_id = chat_id or CHAT_ID
    if not (BOT_TOKEN and chat_id):
        log.warning("Telegram not configured, message not sent: %s", text)
        return
    try:
        r = requests.post(
            f"{TG_API}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=20,
        )
        if not r.ok:
            log.error("Telegram error %s: %s", r.status_code, r.text[:300])
    except Exception as e:
        log.error("Telegram send failed: %s", e)


def status_text():
    if not state["sizes"]:
        err = f"\nLast error: {state['last_error']}" if state["last_error"] else ""
        return "No data yet - first check still running." + err
    lines = []
    for size, avail in state["sizes"].items():
        icon = "✅" if avail in AVAILABLE else "❌"
        lines.append(f"{icon} {size}: {avail}")
    name = state["product_name"] or "Zara item"
    checked = time.strftime("%H:%M:%S", time.localtime(state["last_check"])) if state["last_check"] else "-"
    return f"{name}\n" + "\n".join(lines) + f"\n\nLast check: {checked} (server time)\n{PRODUCT_URL}"


def telegram_commands_loop():
    """Answers /start (shows your chat id) and /status in Telegram."""
    if not BOT_TOKEN:
        return
    offset = None
    while True:
        try:
            params = {"timeout": 50}
            if offset:
                params["offset"] = offset
            r = requests.get(f"{TG_API}/getUpdates", params=params, timeout=60)
            for upd in r.json().get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat = msg.get("chat", {}).get("id")
                text = (msg.get("text") or "").strip().lower()
                if not chat:
                    continue
                if text.startswith("/start"):
                    tg_send(
                        f"Hi! Your chat ID is: {chat}\n\n"
                        "Put it in Render as TELEGRAM_CHAT_ID, then send /status any time.",
                        chat,
                    )
                elif text.startswith("/status"):
                    tg_send(status_text(), chat)
        except Exception as e:
            log.error("getUpdates failed: %s", e)
            time.sleep(10)


# ---------------------------------------------------------------- Zara

def parse_sizes(data):
    """Find every size entry with an 'availability' field anywhere in Zara's JSON."""
    sizes = {}
    color_count = 0

    def walk(node, color_name=None):
        nonlocal color_count
        if isinstance(node, dict):
            if isinstance(node.get("sizes"), list):
                cname = node.get("name") if isinstance(node.get("name"), str) else color_name
                found_here = False
                for s in node["sizes"]:
                    if isinstance(s, dict) and "availability" in s and "name" in s:
                        found_here = True
                        sizes[(cname, str(s["name"]))] = str(s["availability"]).lower()
                if found_here:
                    color_count += 1
            for v in node.values():
                walk(v, color_name)
        elif isinstance(node, list):
            for v in node:
                walk(v, color_name)

    walk(data)
    colors = {c for c, _ in sizes}
    if len(colors) <= 1:
        return {size: avail for (_, size), avail in sizes.items()}
    return {f"{size} ({c})": avail for (c, size), avail in sizes.items()}


def fetch_product(session):
    def get():
        return session.get(PRODUCT_URL, params={"ajax": "true"}, headers=HEADERS, timeout=30)

    r = get()
    if r.status_code != 200 or "json" not in r.headers.get("Content-Type", ""):
        # Pick up cookies from the home page and try once more
        session.get("https://www.zara.com/pl/", headers={**HEADERS, "Accept": "text/html"}, timeout=30)
        time.sleep(2)
        r = get()
    if r.status_code != 200:
        raise RuntimeError(f"Zara returned HTTP {r.status_code}")
    data = r.json()
    sizes = parse_sizes(data)
    if not sizes:
        raise RuntimeError("Could not find sizes in Zara's response (page format may have changed)")
    name = None
    prod = data.get("product") if isinstance(data, dict) else None
    if isinstance(prod, dict):
        name = prod.get("name")
    return name, sizes


def checker_loop():
    session = requests.Session()
    prev_available = None
    fails = 0
    while True:
        try:
            name, sizes = fetch_product(session)
            state.update(product_name=name, sizes=sizes, last_check=time.time(), last_error=None)
            available = {s for s, a in sizes.items() if a in AVAILABLE}
            log.info("Sizes: %s", sizes)

            if prev_available is None:
                tg_send("🤖 Restock bot is running.\n\n" + status_text())
            else:
                back = sorted(available - prev_available)
                if back:
                    tg_send(
                        f"🔥 BACK IN STOCK: {', '.join(back)}\n"
                        f"{name or 'Zara item'}\n\n{PRODUCT_URL}"
                    )
            prev_available = available
            if fails >= 6:
                tg_send("✅ Bot can read Zara again.")
            fails = 0
        except Exception as e:
            fails += 1
            state["last_error"] = str(e)
            log.error("Check failed (%d in a row): %s", fails, e)
            if fails == 6:
                tg_send(f"⚠️ Bot can't read Zara (6 failed checks in a row): {e}")
            session = requests.Session()  # fresh cookies next time
        time.sleep(INTERVAL + random.randint(0, 30))


# ---------------------------------------------------------------- Web server (keeps Render alive)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = status_text().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    if not BOT_TOKEN:
        log.error("TELEGRAM_BOT_TOKEN is not set!")
    threading.Thread(target=checker_loop, daemon=True).start()
    threading.Thread(target=telegram_commands_loop, daemon=True).start()
    port = int(os.environ.get("PORT", "10000"))
    log.info("Web server on port %d", port)
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
