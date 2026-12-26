#!/usr/bin/env python3
"""
tg-config-sub: کانفیگ‌ها را از کانال‌های عمومی تلگرام جمع می‌کند، تست می‌کند،
و یک لینک سابسکریپشن می‌سازد که هر N دقیقه (پیش‌فرض ۱۰) آپدیت می‌شود.

فقط کتابخانه‌های استاندارد پایتون. نیاز به توکن یا اکانت نداره:
از صفحه‌ی عمومی وب تلگرام (t.me/s/<channel>) استفاده می‌کنه.

دستورها:
  python3 tg_sub.py once          # یک بار اجرا (جمع‌آوری + تست + ساخت خروجی)
  python3 tg_sub.py serve         # سرور سابسکریپشن + آپدیت هر ۱۰ دقیقه
"""

import argparse
import base64
import concurrent.futures
import html
import http.server
import json
import os
import re
import socket
import socketserver
import ssl
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
CHANNELS_FILE = os.path.join(BASE, "channels.txt")
OUT_DIR = os.path.join(BASE, "output")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

PROTO_RE = re.compile(r"(?:vless|vmess|trojan|ss)://[^\s<>\"']+")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# ۱) جمع‌آوری از کانال‌های تلگرام
# ---------------------------------------------------------------------------

def load_channels():
    chans = []
    if os.path.exists(CHANNELS_FILE):
        with open(CHANNELS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip().lstrip("@")
                if line and not line.startswith("#"):
                    chans.append(line)
    return chans


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")


def scrape_channel(name, pages=3):
    """چند صفحه‌ی آخر کانال رو می‌گیره (با پارامتر before برای صفحه‌های قبلی)."""
    found = []
    before = None
    for _ in range(pages):
        url = f"https://t.me/s/{name}" + (f"?before={before}" if before else "")
        try:
            page = fetch(url)
        except Exception as e:
            log(f"  ⚠️ {name}: {e}")
            break
        text = html.unescape(page)
        found += PROTO_RE.findall(text)
        ids = [int(x) for x in re.findall(r'data-post="[^/"]+/(\d+)"', page)]
        if not ids or min(ids) == before:
            break
        before = min(ids)
    log(f"  {name}: {len(found)} لینک خام")
    return found


USERNAME_RE = re.compile(r"(?:t\.me/|@)([A-Za-z][A-Za-z0-9_]{4,31})")
SKIP_NAMES = {"joinchat", "share", "proxy", "socks", "iv", "addstickers",
              "addemoji", "s", "boost", "premium", "durov", "telegram"}
FOUND_FILE = os.path.join(BASE, "channels_found.txt")


def scrape_full(name, pages=2):
    """لینک‌های کانفیگ + یوزرنیم کانال‌های دیگه‌ای که در پست‌ها منشن/لینک شدن."""
    found, mentions, before = [], set(), None
    for _ in range(pages):
        url = f"https://t.me/s/{name}" + (f"?before={before}" if before else "")
        try:
            page = fetch(url)
        except Exception:
            break
        text = html.unescape(page)
        found += PROTO_RE.findall(text)
        mentions.update(m.lower() for m in USERNAME_RE.findall(text))
        ids = [int(x) for x in re.findall(r'data-post="[^/"]+/(\d+)"', page)]
        if not ids or min(ids) == before:
            break
        before = min(ids)
    return found, mentions


def discover(seeds, max_channels=150, pages=2, delay=1.0):
    """
    crawl: از seedها شروع می‌کنه؛ فقط از کانال‌هایی که کانفیگ دارن
    کانال‌های جدید (منشن/لینک‌شده) رو به صف اضافه می‌کنه.
    کانال‌های دارای کانفیگ در channels_found.txt ذخیره می‌شن تا اجراهای بعدی بزرگ‌تر بشن.
    """
    queue = list(dict.fromkeys(s.lower() for s in seeds))
    visited, productive, raw = set(), [], []
    while queue and len(visited) < max_channels:
        batch = []
        while queue and len(batch) < 4 and len(visited) + len(batch) < max_channels:
            c = queue.pop(0)
            if c not in visited:
                visited.add(c)
                batch.append(c)
        if not batch:
            break
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda c: (c,) + scrape_full(c, pages), batch))
        for c, links, mentions in results:
            if links:
                productive.append(c)
                raw += links
                log(f"  ✔ {c}: {len(links)} لینک")
                for m in mentions:
                    if (m not in visited and m not in queue and m not in SKIP_NAMES
                            and not m.endswith("bot")):
                        queue.append(m)
        time.sleep(delay)
    log(f"🕸️ crawl تموم شد: {len(visited)} کانال بررسی، {len(productive)} کانال کانفیگ‌دار")
    # ادغام با لیست قبلی
    known = set()
    if os.path.exists(FOUND_FILE):
        with open(FOUND_FILE, encoding="utf-8") as f:
            known = {l.strip() for l in f if l.strip()}
    known |= set(productive)
    with open(FOUND_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(known)) + "\n")
    return raw


def collect(channels):
    # seedها = channels.txt + کانال‌های کانفیگ‌دار اجراهای قبلی
    seeds = list(channels)
    if os.path.exists(FOUND_FILE):
        with open(FOUND_FILE, encoding="utf-8") as f:
            seeds += [l.strip() for l in f if l.strip()]
    return discover(seeds)


# ---------------------------------------------------------------------------
# ۲) نرمال‌سازی و حذف تکراری
# ---------------------------------------------------------------------------

def b64decode_loose(s):
    s = s.strip()
    s += "=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s).decode("utf-8", "replace")
    except Exception:
        return ""


def parse_endpoint(link):
    """برمی‌گردونه (host, port, key) برای حذف تکراری و تست."""
    try:
        if link.startswith("vmess://"):
            d = json.loads(b64decode_loose(link[8:].split("#")[0]))
            host, port = d.get("add", ""), int(d.get("port", 0))
            key = f"vmess|{host}|{port}|{d.get('id','')}"
        else:
            body = link.split("#")[0]
            proto, rest = body.split("://", 1)
            if "@" in rest:
                userinfo, hostport = rest.rsplit("@", 1)
            else:
                # ss با فرمت کامل base64
                decoded = b64decode_loose(rest.split("?")[0])
                if "@" not in decoded:
                    return None
                userinfo, hostport = decoded.rsplit("@", 1)
            hostport = hostport.split("?")[0].split("/")[0]
            host, _, port = hostport.rpartition(":")
            host = host.strip("[]")
            port = int(port)
            key = f"{proto}|{host}|{port}|{userinfo}"
        if not host or not (0 < port < 65536):
            return None
        return host, port, key
    except Exception:
        return None


def dedupe(raw):
    seen, out = set(), []
    for link in raw:
        link = link.strip()
        ep = parse_endpoint(link)
        if not ep or ep[2] in seen:
            continue
        seen.add(ep[2])
        out.append((link, ep[0], ep[1]))
    return out


# ---------------------------------------------------------------------------
# ۳) تست: زمان اتصال TCP به سرور (سبک و سریع)
# ---------------------------------------------------------------------------

def tcp_latency(host, port, timeout=3.0):
    t0 = time.time()
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        return (time.time() - t0) * 1000
    except Exception:
        return None


def tls_latency(host, port, sni, timeout=4.0):
    """TCP + TLS handshake با SNI مشخص (برای کانفیگ‌های tls/ws/grpc)."""
    t0 = time.time()
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        s = ctx.wrap_socket(raw, server_hostname=sni or host)
        s.close()
        return (time.time() - t0) * 1000
    except Exception:
        return None


def link_test(link, host, port):
    """اگه کانفیگ TLS باشه با handshake تست می‌شه، وگرنه TCP ساده."""
    tls, sni = False, None
    try:
        if link.startswith("vmess://"):
            d = json.loads(b64decode_loose(link[8:].split("#")[0]))
            tls = d.get("tls") == "tls"
            sni = d.get("sni") or d.get("host") or None
        else:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(link.split("#")[0]).query)
            tls = q.get("security", [""])[0] in ("tls",)
            sni = (q.get("sni", [None])[0] or q.get("host", [None])[0])
    except Exception:
        pass
    if tls:
        lat = tls_latency(host, port, sni)
        if lat is not None:
            return lat
        return None  # TLS تست نشد → رد
    return tcp_latency(host, port)


def test_all(items, workers=50):
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(link_test, link, h, p): (link, h, p) for link, h, p in items}
        for f in concurrent.futures.as_completed(futs):
            lat = f.result()
            if lat is not None:
                link, h, p = futs[f]
                results.append((lat, link))
    results.sort()
    return results


def proto_of(link):
    return link.split("://", 1)[0].lower()


# ---------------------------------------------------------------------------
# ۴) ساخت خروجی و سابسکریپشن
# ---------------------------------------------------------------------------

def build(top_n):
    channels = load_channels()
    if not channels:
        log("❌ channels.txt خالیه. نام کانال‌های عمومی رو (هر خط یکی) اضافه کن.")
        return None
    log(f"📥 جمع‌آوری از {len(channels)} کانال ...")
    raw = collect(channels)
    items = dedupe(raw)
    log(f"🔎 {len(raw)} لینک خام → {len(items)} لینک یکتا. تست اتصال ...")
    alive = test_all(items)
    log(f"✅ {len(alive)} کانفیگ زنده")
    top = [link for _, link in alive[:top_n]]

    text = "\n".join(top)
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "sub.txt"), "w", encoding="utf-8") as f:
        f.write(text + "\n")
    with open(os.path.join(OUT_DIR, "sub.b64"), "w", encoding="utf-8") as f:
        f.write(b64)

    # خروجی جدا برای هر پروتکل (از کل کانفیگ‌های زنده، نه فقط ۵۰ تای برتر)
    by_proto = {}
    for _, link in alive:
        by_proto.setdefault(proto_of(link), []).append(link)
    for proto, links in by_proto.items():
        with open(os.path.join(OUT_DIR, f"{proto}.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(links) + "\n")

    with open(os.path.join(OUT_DIR, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "raw": len(raw), "unique": len(items), "alive": len(alive),
            "published": len(top),
            "alive_by_protocol": {k: len(v) for k, v in by_proto.items()},
        }, f, ensure_ascii=False, indent=2)
    log(f"💾 {len(top)} کانفیگ برتر در sub.txt/sub.b64 و "
        f"{len(alive)} زنده در فایل‌های پروتکلی ({', '.join(sorted(by_proto))}).")
    return len(top)


# ---------------------------------------------------------------------------
# ۵) سرور سابسکریپشن + حلقه‌ی آپدیت هر N دقیقه
# ---------------------------------------------------------------------------

def updater(top_n, interval):
    while True:
        try:
            build(top_n)
        except Exception as e:
            log(f"⚠️ خطا در آپدیت: {e}")
        time.sleep(interval)


def serve(port, top_n, interval):
    threading.Thread(target=updater, args=(top_n, interval), daemon=True).start()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            fname = "sub.txt" if path in ("/", "/sub", "/sub.txt") else None
            if path == "/b64":
                fname = "sub.b64"
            if not fname:
                self.send_response(404)
                self.end_headers()
                return
            try:
                with open(os.path.join(OUT_DIR, fname), "rb") as f:
                    body = f.read()
            except FileNotFoundError:
                body = b"not ready yet"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Profile-Update-Interval", str(max(1, interval // 3600)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("0.0.0.0", port), H) as srv:
        log(f"🌐 سابسکریپشن روی پورت {port} | / (plain) | /b64 (base64)")
        srv.serve_forever()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["once", "serve"])
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--top", type=int, default=50, help="تعداد کانفیگ نهایی")
    p.add_argument("--interval", type=int, default=600, help="ثانیه (۶۰۰ = ۱۰ دقیقه)")
    a = p.parse_args()
    if a.command == "once":
        build(a.top)
    else:
        serve(a.port, a.top, a.interval)


if __name__ == "__main__":
    main()
