"""RaiEdition Köprü — Discord'u Türkiye'deki DNS + SNI engelinden geçiren yerel köprü.

Sürücü yok, VPN yok. Sadece 127.0.0.1 üzerinde çalışır:
  * 127.0.0.1:8881  HTTP CONNECT proxy (yalnızca Discord buna yönlendirilir)
  * 127.0.0.1:8880  kontrol paneli (arayüz + JSON API + proxy.pac)

Nasıl geçer:
  * DNS  -> şifreli DoH (1.1.1.1 / 8.8.8.8, IP üzerinden, SNI'siz)
  * SNI  -> TLS ClientHello'yu SNI'nin ortasından iki TLS kaydına böler (tlsrec).
            Gerekirse ilk baytı TTL=1 ile gönderip (disorder) DPI'yi şaşırtır.
Akıllı koruma: düzenli kendini test eder, yöntem çalışmazsa diğerine geçer.
Yalnızca Python standart kütüphanesi kullanılır.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
import winreg
from collections import deque
from pathlib import Path

VERSION = "3.0.6"
FROZEN = bool(getattr(sys, "frozen", False))  # RaiEdition.exe olarak paketlendi mi
BASE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
RES = Path(getattr(sys, "_MEIPASS", BASE))  # exe'nin içine gömülü dosyalar
PROXY_PORT = 8881
UI_PORT = 8880
HOST = "127.0.0.1"
CONFIG_FILE = BASE / "ayarlar.json"
STATS_FILE = BASE / "istatistik.json"
LOG_FILE = BASE / "kopru.log"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
INET_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
RUN_NAME = "RaiEdition Kopru"
PAC_URL = f"http://{HOST}:{UI_PORT}/proxy.pac"
STRATEGIES = ("tlsrec", "snibasi", "coklu", "tcpseg", "disorder")
STRAT_NAMES = {"tlsrec": "TLS Bölme", "snibasi": "SNI Başı", "coklu": "Çoklu Bölme", "tcpseg": "TCP Bölme", "disorder": "Disorder"}
WATCHDOG_EVERY = 45

DISCORD_DOMAINS = [
    "discord.com", "discord.gg", "discordapp.com", "discordapp.net", "discord.media",
    "discordcdn.com", "discord.new", "discord.gift", "discord.gifts", "dis.gd",
    "discord.dev", "discordstatus.com", "discord.co", "discord.design", "discord.tools",
]
ROBLOX_DOMAINS = ["roblox.com", "rbxcdn.com", "rbx.com", "rbxtrk.com", "robloxlabs.com", "rbxinfra.com"]
ROBLOX_SERVICES = [
    ("Site", "www.roblox.com"),
    ("API", "apis.roblox.com"),
    ("Giriş", "auth.roblox.com"),
    ("Oyuna Katılma", "gamejoin.roblox.com"),
    ("İçerik", "assetdelivery.roblox.com"),
    ("Ayarlar", "clientsettingscdn.roblox.com"),
]
SERVICES = [
    ("API", "discord.com"),
    ("Gateway", "gateway.discord.gg"),
    ("CDN", "cdn.discordapp.com"),
    ("Medya", "media.discordapp.net"),
    ("Ses", "latency.discord.media"),
    ("Durum", "discordstatus.com"),
]

import logging.handlers  # noqa: E402

# günlük en fazla ~2 MB (1 MB + bir yedek); eskiden sınırsız büyüyordu
_log_handler = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=1, encoding="utf-8", delay=True)
_log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
log = logging.getLogger("kopru")

DEFAULT_CONFIG = {"strategy": "tlsrec", "launch_discord_on_start": True, "auto_heal": True, "sites": [], "pac_rev": 0,
                  "heal_discord": True, "wake_refresh": True, "mini": True, "mini_pos": None, "mini_small": False,
                  "notify": True, "site_watch": True, "ignored": [], "apps": [], "py_hook": True,
                  "brand": "RaiEdition"}  # imza yazısı (arkadaşlara özel kurulumda değişir, ör. SYCES)
# Uygulamalar › bilgisayarda aranan, köprüyle açılabilen bilinen programlar (Steam ve Spotify bilerek yok).
KNOWN_APPS = [("Telegram", r"%APPDATA%\Telegram Desktop\Telegram.exe"),
              ("Slack", r"%LOCALAPPDATA%\slack\slack.exe"),
              ("Signal", r"%LOCALAPPDATA%\Programs\signal-desktop\Signal.exe"),
              ("Element", r"%LOCALAPPDATA%\element-desktop\Element.exe"),
              ("Guilded", r"%LOCALAPPDATA%\Programs\Guilded\Guilded.exe"),
              ("Revolt", r"%LOCALAPPDATA%\Programs\revolt-desktop\Revolt.exe")]
# Siteler › Hazır liste. Köprü her birini kullanıcının hattında test eder; engelli olmayanlar gri görünür.
READY_SITES = ["wattpad.com", "pixiv.net", "pastebin.com", "rentry.co",
               "fanfiction.net", "protonvpn.com", "nordvpn.com", "psiphon.ca"]
DISCORD_STUCK_AFTER = 60  # sn: Discord açık ama gateway bağlantısı yoksa bu süreden sonra toparlanır


def _read_json(path: Path, default: dict) -> dict:
    try:
        return {**default, **json.loads(path.read_text(encoding="utf-8"))}
    except Exception:
        return dict(default)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


CONFIG = _read_json(CONFIG_FILE, DEFAULT_CONFIG)
for _k in ("warp", "warp_sites", "warp_mode"):
    CONFIG.pop(_k, None)
# Portlar ayarlanabilir: 8880/8881 başka bir programdaysa kurulum boş bir çift seçip buraya yazar.
try:
    UI_PORT = int(CONFIG.get("ui_port") or UI_PORT)
    PROXY_PORT = int(CONFIG.get("proxy_port") or PROXY_PORT)
except (TypeError, ValueError):
    pass
PAC_URL = f"http://{HOST}:{UI_PORT}/proxy.pac"
if CONFIG.get("strategy") not in STRATEGIES:
    CONFIG["strategy"] = "tlsrec"


def save_config() -> None:
    _write_json(CONFIG_FILE, CONFIG)


# ----------------------------------------------------------------------------- stats + events
class Stats:
    def __init__(self) -> None:
        persisted = _read_json(STATS_FILE, {"lifetime_bytes": 0, "sessions": 0, "heals": 0})
        self.lifetime_base = int(persisted["lifetime_bytes"])
        self.sessions = int(persisted["sessions"]) + 1
        self.heals = int(persisted["heals"])
        self.started = time.time()
        self.active = 0
        self.total = 0
        self.failed = 0
        self.up = 0
        self.down = 0
        self.last_test_ms: float | None = None
        self.last_test_ok: bool | None = None
        self.roblox_ms: float | None = None
        self.roblox_ok: bool | None = None
        self.history: deque[int] = deque(maxlen=120)
        self._last_bytes = 0
        self.recent: deque[dict] = deque(maxlen=8)

    def tick(self) -> None:
        now = self.up + self.down
        self.history.append(now - self._last_bytes)
        self._last_bytes = now

    @property
    def lifetime(self) -> int:
        return self.lifetime_base + self.up + self.down

    def persist(self) -> None:
        _write_json(STATS_FILE, {"lifetime_bytes": self.lifetime, "sessions": self.sessions, "heals": self.heals})


STATS = Stats()
EVENTS: deque[dict] = deque(maxlen=60)
# Discord'un köprüden geçen bağlantıları: gw = açık gateway (websocket) sayısı, voice = açık ses bağlantısı,
# io = son veri akışı (güncelleme indirirken takıldı sanılmasın diye), since = Discord'un açık görüldüğü an.
DC: dict = {"gw": 0, "voice": 0, "gw_seen": 0.0, "io": 0.0, "since": 0.0, "fixes": deque(maxlen=3)}
PING: dict[str, deque] = {"discord": deque(maxlen=24), "roblox": deque(maxlen=24)}
_event_seq = 0


def event(kind: str, text: str) -> None:
    """kind: ok | info | warn | bad"""
    global _event_seq
    _event_seq += 1
    EVENTS.appendleft({"id": _event_seq, "t": time.time(), "kind": kind, "text": text})
    log.info("olay [%s] %s", kind, text)


# ----------------------------------------------------------------------------- DoH
DOH_ENDPOINTS = [
    "https://1.1.1.1/dns-query?name={}&type=A",
    "https://8.8.8.8/resolve?name={}&type=A",
]
# Windows'ta bir proxy açıksa (VPN/proxy programları) urllib istekleri ona gönderir; şifreli DNS ve
# köprünün kendi adresi (127.0.0.1) her zaman doğrudan gitmeli.
NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_dns_cache: dict[str, tuple[float, list[str]]] = {}
_dns_refreshing: set[str] = set()
SPLIT_DELAY = 0.001  # ölçüldü: 0 ms'de de DPI'yi geçiyor; 1 ms güvenlik payı
STALE_OK = 6 * 3600  # süresi dolmuş kayıt arka planda yenilenirken bu kadar süre kullanılabilir


def _doh_one(url: str, name: str) -> tuple[list[str], int]:
    try:
        req = urllib.request.Request(url.format(name), headers={"accept": "application/dns-json"})
        with NOPROXY.open(req, timeout=4) as r:
            data = json.loads(r.read())
        answers = [a for a in data.get("Answer", []) if a.get("type") == 1]
        if answers:
            return [a["data"] for a in answers], min(int(a.get("TTL", 300)) for a in answers)
    except Exception:
        pass
    return [], 300


async def _connect_ms(ip: str) -> float:
    t = time.perf_counter()
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, 443), 1.5)
        w.close()
        return (time.perf_counter() - t) * 1000
    except Exception:
        return 9e9


async def _lookup(name: str) -> list[str]:
    """Ask both DoH resolvers, merge the answers and sort the IPs fastest-first."""
    tasks = [asyncio.create_task(asyncio.to_thread(_doh_one, u, name)) for u in DOH_ENDPOINTS]
    ips: list[str] = []
    ttl = 300
    pending = set(tasks)
    while pending:
        done, pending = await asyncio.wait(pending, timeout=None if not ips else 0.15,
                                           return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break  # ikinci çözücü geç kaldı; birincinin cevabı yeter
        for d in done:
            got, t = d.result()
            ips += [i for i in got if i not in ips]
            ttl = min(ttl, t) if got else ttl
    if not ips:
        raise OSError(f"DoH çözülemedi: {name}")
    if len(ips) > 1:
        times = await asyncio.gather(*(_connect_ms(i) for i in ips[:8]))
        ips = [i for _, i in sorted(zip(times, ips[:8]))]
    _dns_cache[name] = (time.time() + max(120, min(ttl, 3600)), ips)
    return ips


async def _refresh(name: str) -> None:
    try:
        await _lookup(name)
    except Exception:
        pass
    finally:
        _dns_refreshing.discard(name)


async def resolve(name: str) -> list[str]:
    try:
        socket.inet_aton(name)
        return [name]
    except OSError:
        pass
    hit = _dns_cache.get(name)
    now = time.time()
    if hit:
        if hit[0] > now:
            return hit[1]
        if now - hit[0] < STALE_OK:  # eskiyi hemen kullan, arka planda yenile
            if name not in _dns_refreshing:
                _dns_refreshing.add(name)
                asyncio.create_task(_refresh(name))
            return hit[1]
    return await _lookup(name)


async def prewarm() -> None:
    hosts = [h for _, h in SERVICES + ROBLOX_SERVICES] + ["updates.discord.com", "status.discord.com", "metrics.roblox.com"]
    await asyncio.gather(*(_refresh(h) for h in hosts))


# ----------------------------------------------------------------------------- TLS split
def find_sni(hello: bytes) -> tuple[int, int] | None:
    """Return (offset, length) of the SNI host name inside a TLS ClientHello record."""
    try:
        if hello[0] != 0x16 or hello[5] != 0x01:
            return None
        p = 5 + 4 + 2 + 32  # record hdr, handshake hdr, version, random
        p += 1 + hello[p]  # session id
        p += 2 + int.from_bytes(hello[p:p + 2], "big")  # cipher suites
        p += 1 + hello[p]  # compression
        end = p + 2 + int.from_bytes(hello[p:p + 2], "big")
        p += 2
        while p + 4 <= end:
            etype = int.from_bytes(hello[p:p + 2], "big")
            elen = int.from_bytes(hello[p + 2:p + 4], "big")
            if etype == 0:  # server_name
                nlen = int.from_bytes(hello[p + 7:p + 9], "big")
                return p + 9, nlen
            p += 4 + elen
    except IndexError:
        pass
    return None


def split_records(hello: bytes, cuts: list[int] | None = None) -> list[bytes]:
    """Re-frame one ClientHello record into several records. `cuts` are offsets inside the
    record body; by default one cut in the middle of the SNI host name (tlsrec)."""
    sni = find_sni(hello)
    if not sni:
        return [hello]
    off, ln = sni
    body = hello[5:]
    hdr = hello[:3]
    if cuts is None:
        cuts = [off - 5 + max(1, ln // 2)]
    pts = sorted({c for c in cuts if 0 < c < len(body)})
    out, prev = [], 0
    for c in pts + [len(body)]:
        out.append(hdr + (c - prev).to_bytes(2, "big") + body[prev:c])
        prev = c
    return out


def hello_parts(hello: bytes, strategy: str) -> list[bytes]:
    """Bir yöntem için ClientHello'nun hangi parçalar hâlinde gönderileceği."""
    sni = find_sni(hello)
    if not sni:
        return [hello]
    off, ln = sni
    mid = off - 5 + max(1, ln // 2)
    if strategy == "snibasi":  # SNI'nin ilk harfinden hemen sonra
        return split_records(hello, [off - 5 + 1])
    if strategy == "coklu":  # SNI'yi üç yerden kesip dört kayıt
        return split_records(hello, [off - 5 + 1, mid, off - 5 + ln - 1])
    if strategy == "tcpseg":  # TLS kaydı aynı, sadece TCP paketi SNI'nin ortasından ikiye
        return [hello[:mid + 5], hello[mid + 5:]]
    return split_records(hello)


async def read_client_hello(reader: asyncio.StreamReader) -> bytes:
    head = await reader.readexactly(5)
    if head[0] != 0x16:
        return head
    length = int.from_bytes(head[3:5], "big")
    return head + await reader.readexactly(length)


async def send_hello(writer: asyncio.StreamWriter, hello: bytes, strategy: str) -> None:
    parts = hello_parts(hello, strategy)
    sock: socket.socket | None = writer.get_extra_info("socket")
    if sock is not None:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if strategy == "disorder" and sock is not None and len(parts) == 2:
        data = parts[0] + parts[1]
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 1)
        writer.write(data[:1]); await writer.drain(); await asyncio.sleep(SPLIT_DELAY)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 64)
        writer.write(data[1:]); await writer.drain()
        return
    for i, part in enumerate(parts):
        writer.write(part)
        await writer.drain()
        if i < len(parts) - 1:
            await asyncio.sleep(SPLIT_DELAY)


# ----------------------------------------------------------------------------- proxy
async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, attr: str, dc: bool = False) -> None:
    try:
        while data := await src.read(65536):
            dst.write(data)
            setattr(STATS, attr, getattr(STATS, attr) + len(data))
            if dc:
                DC["io"] = time.time()
            await dst.drain()
    except (ConnectionError, asyncio.IncompleteReadError, OSError):
        pass
    finally:
        try:
            dst.close()
        except Exception:
            pass


async def open_upstream(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    ips = await resolve(host)
    last: Exception | None = None
    for ip in ips[:3]:
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), 4)
            sock = w.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return r, w
        except Exception as e:
            last = e
    raise OSError(f"{host}:{port} bağlanılamadı ({last})")


async def handle_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    STATS.active += 1
    STATS.total += 1
    target = "?"
    gw = voice = False
    csock = writer.get_extra_info("socket")
    if csock is not None:
        csock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        line = await asyncio.wait_for(reader.readline(), 15)
        if not line.strip():
            return  # proxy_guard'ın yoklaması: bağlanıp hemen kapatır
        method, target, _ = line.decode("latin-1").split(" ", 2)
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass
        if method.upper() != "CONNECT":
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        host, _, port_s = target.rpartition(":")
        port = int(port_s)
        up_r, up_w = await open_upstream(host.strip("[]"), port)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        if port == 443:
            hello = await asyncio.wait_for(read_client_hello(reader), 15)
            await send_hello(up_w, hello, CONFIG["strategy"])
            STATS.up += len(hello)
        STATS.recent.appendleft({"host": host, "t": time.time()})
        h = host.strip("[]").lower()
        dc = any(h == d or h.endswith("." + d) for d in DISCORD_DOMAINS)
        if dc:
            DC["io"] = time.time()
            if h.startswith("gateway") and h.endswith("discord.gg"):
                gw = True
                DC["gw"] += 1
                DC["gw_seen"] = time.time()
            elif h.endswith("discord.media"):
                voice = True
                DC["voice"] += 1
        await asyncio.gather(pipe(reader, up_w, "up", dc), pipe(up_r, writer, "down", dc))
    except Exception as e:
        STATS.failed += 1
        log.warning("bağlantı hatası %s: %s", target, e)
    finally:
        if gw:
            DC["gw"] -= 1
            DC["gw_seen"] = time.time()
        if voice:
            DC["voice"] -= 1
        STATS.active -= 1
        try:
            writer.close()
        except Exception:
            pass


# ----------------------------------------------------------------------------- probes
_SSL_CTX: ssl.SSLContext | None = None


def _ssl_ctx() -> ssl.SSLContext:
    """Sertifika deposunu bir kez yükle; her testte yeniden yüklemek olay döngüsünü bekletiyordu."""
    global _SSL_CTX
    if _SSL_CTX is None:
        _SSL_CTX = ssl.create_default_context()
        # Windows'un henüz indirmediği kök sertifikalar (ör. SSL.com) için certifi listesi de yüklenir
        for ca in (RES / "cacert.pem", BASE / "pyyama" / "cacert.pem"):
            if ca.exists():
                try:
                    _SSL_CTX.load_verify_locations(str(ca))
                    break
                except Exception:
                    pass
    return _SSL_CTX


async def tls_probe(host: str, strategy: str | None = None, http_path: str | None = None) -> dict:
    """DoH resolve + split TLS handshake (+ optional GET). Returns {ok, ms, status}."""
    strategy = strategy or CONFIG["strategy"]
    t0 = time.perf_counter()
    w = None
    try:
        await resolve(host)
        tc = time.perf_counter()
        r, w = await open_upstream(host, 443)
        rtt = max(1, round((time.perf_counter() - tc) * 1000))
        ctx = _ssl_ctx()
        bio_in, bio_out = ssl.MemoryBIO(), ssl.MemoryBIO()
        obj = ctx.wrap_bio(bio_in, bio_out, server_hostname=host)

        async def flush() -> None:
            if out := bio_out.read():
                w.write(out)
                await w.drain()

        try:
            obj.do_handshake()
        except ssl.SSLWantReadError:
            pass
        await send_hello(w, bio_out.read(), strategy)
        while True:
            data = await asyncio.wait_for(r.read(65536), 8)
            if not data:
                raise ConnectionError("sunucu bağlantıyı kesti")
            bio_in.write(data)
            try:
                obj.do_handshake()
                await flush()
                break
            except ssl.SSLWantReadError:
                await flush()
        status = "TLS tamam"
        if http_path:
            obj.write(f"GET {http_path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            await flush()
            resp = b""
            while b"\r\n" not in resp:
                data = await asyncio.wait_for(r.read(65536), 8)
                if not data:
                    break
                bio_in.write(data)
                try:
                    resp += obj.read(65536)
                except ssl.SSLWantReadError:
                    pass
            status = resp.split(b"\r\n")[0].decode(errors="ignore")
            if not status.startswith("HTTP/1.1 2"):
                return {"ok": False, "ms": None, "status": status or "boş cevap"}
        return {"ok": True, "ms": rtt, "total": round((time.perf_counter() - t0) * 1000), "status": status}
    except Exception as e:
        return {"ok": False, "ms": None, "status": str(e) or type(e).__name__}
    finally:
        if w is not None:
            try:
                w.close()
            except Exception:
                pass


async def self_test() -> dict:
    res = await tls_probe("discord.com", http_path="/api/v9/gateway")
    STATS.last_test_ok, STATS.last_test_ms = res["ok"], res["ms"]
    return res


async def roblox_test() -> dict:
    res = await tls_probe("www.roblox.com")
    STATS.roblox_ok, STATS.roblox_ms = res["ok"], res["ms"]
    return res


async def services_check(app: str = "discord") -> list[dict]:
    svcs = ROBLOX_SERVICES if app == "roblox" else SERVICES
    results = await asyncio.gather(*(tls_probe(h) for _, h in svcs))
    return [{"name": n, "host": h, **r} for (n, h), r in zip(svcs, results)]


# ----------------------------------------------------------------------------- smart guard + yöntem bulucu (1)
STRAT_SCAN: dict = {"t": 0.0, "items": [], "busy": False}
_scan_lock = asyncio.Lock()


async def scan_strategies() -> list[dict]:
    """Bütün yöntemleri aynı anda gerçek Discord isteğiyle dener. ms = el sıkışmanın toplam süresi."""
    async with _scan_lock:
        STRAT_SCAN["busy"] = True
        try:
            res = await asyncio.gather(*(tls_probe("discord.com", strategy=s, http_path="/api/v9/gateway")
                                         for s in STRATEGIES))
            items = [{"s": s, "name": STRAT_NAMES[s], "ok": r["ok"], "ms": r.get("total") if r["ok"] else None}
                     for s, r in zip(STRATEGIES, res)]
            STRAT_SCAN.update(t=time.time(), items=items)
            return items
        finally:
            STRAT_SCAN["busy"] = False


def _best(items: list[dict]) -> dict | None:
    good = [i for i in items if i["ok"]]
    return min(good, key=lambda i: i["ms"] or 9e9) if good else None


async def watchdog() -> None:
    await asyncio.sleep(5)
    first = True
    stuck = False  # "hiçbir yöntem geçmiyor" bildirimi bir kez gitsin
    while True:
        res = await self_test()
        await roblox_test()
        if first:
            event("ok" if res["ok"] else "bad",
                  f"Discord'a ulaşıldı · {res['ms']} ms" if res["ok"] else f"Discord'a ulaşılamadı · {res['status']}")
            first = False
            if res["ok"]:
                asyncio.create_task(scan_strategies())  # sadece kart dolsun; çalışan yöntemi değiştirmez
        if res["ok"]:
            stuck = False
        elif CONFIG.get("auto_heal", True):
            current = CONFIG["strategy"]
            items = await scan_strategies()
            if any(i["s"] == current and i["ok"] for i in items):
                STATS.last_test_ok = True  # anlık bir aksaklıktı
            elif best := _best(items):
                CONFIG["strategy"] = best["s"]
                save_config()
                STATS.heals += 1
                STATS.last_test_ok, STATS.last_test_ms = True, best["ms"]
                event("warn", f"Engel değişti · {STRAT_NAMES[current]} çalışmıyor → {best['name']} seçildi")
                notify("warn", "Engel değişti", f"{STRAT_NAMES[current]} artık geçmiyor. {best['name']} yöntemine geçildi, Discord çalışıyor.")
                stuck = False
            else:
                event("bad", "Hiçbir yöntem geçemedi · internet bağlantını kontrol et")
                if not stuck and await asyncio.to_thread(_local_ip):
                    notify("bad", "Discord'a ulaşılamıyor", "Köprü 5 yöntemin hiçbiriyle geçemedi. İnternet bağlantını kontrol et.")
                    stuck = True
        STATS.persist()
        await asyncio.sleep(WATCHDOG_EVERY)


def _local_ip() -> str | None:
    """Varsayılan rotadaki yerel IP (paket göndermez). Ağ değişimini ve kopmayı anlamak için."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 53))
            return s.getsockname()[0]
    except OSError:
        return None


async def tazele(why: str) -> None:
    """Uykudan / ağ değişiminden sonra: eski DNS cevaplarını at, sık kullanılan adresleri yeniden ısıt."""
    n = len(_dns_cache)
    _dns_cache.clear()
    await asyncio.sleep(2)  # ağ otursun
    await prewarm()
    res = await self_test()
    event("info" if res["ok"] else "warn",
          f"{why} · DNS tazelendi ({n} alan) · " + ("bağlantılar hazır" if res["ok"] else "Discord'a henüz ulaşılamıyor"))


async def discord_toparla() -> None:
    now = time.time()
    DC["fixes"].append(now)
    DC["since"] = DC["gw_seen"] = 0.0
    event("warn", f"Discord {DISCORD_STUCK_AFTER} sn bağlanamadı · köprüyle yeniden başlatılıyor")
    if not await asyncio.to_thread(start_discord):
        event("bad", "Discord yeniden başlatılamadı · kurulu bulunamadı")
        return
    _proc_cache["t"] = 0
    for i in range(60):
        await asyncio.sleep(1)
        if DC["gw"] > 0:
            event("ok", f"Discord toparlandı · {i + 1} sn'de bağlandı")
            notify("ok", "Discord toparlandı", f"Bağlanıyor ekranında takılmıştı. Köprü yeniden açtı, {i + 1} sn'de bağlandı.")
            return
    event("bad", "Discord yeniden başlatıldı ama hâlâ bağlanamadı")


async def bekci() -> None:
    """(4) Discord takılırsa toparla, (5) uykudan ya da ağ değişiminden sonra tazele. 5 sn'de bir, çok hafif."""
    last_wall = time.time()
    last_ip = await asyncio.to_thread(_local_ip)
    offline = last_ip is None
    while True:
        await asyncio.sleep(5)
        now = time.time()
        slept, last_wall = now - last_wall > 30, now

        if CONFIG.get("wake_refresh", True):
            ip = await asyncio.to_thread(_local_ip)
            why = None
            if ip is None:
                offline = True
            elif slept:
                why = "Uykudan uyanıldı"
            elif offline:
                why = "İnternet geri geldi"
            elif ip != last_ip:
                why = f"Ağ değişti · {last_ip} → {ip}"
            if ip:
                offline, last_ip = False, ip
            if why:
                DC["since"] = 0.0  # uyanınca Discord'a da yeniden bağlanması için süre tanı
                asyncio.create_task(tazele(why))
                continue

        if not CONFIG.get("heal_discord", True):
            continue
        if not discord_running():
            DC["since"] = 0.0
            continue
        if not DC["since"]:
            DC["since"] = now
        if DC["gw"] > 0 or DC["voice"] > 0:
            DC["gw_seen"] = now
            continue
        quiet = now - max(DC["since"], DC["gw_seen"])
        busy = now - DC["io"] < 20  # güncelleme iniyor olabilir
        recent = [t for t in DC["fixes"] if now - t < 3600]
        if (quiet >= DISCORD_STUCK_AFTER and not busy and STATS.last_test_ok is not False
                and (not recent or now - recent[-1] > 300) and len(recent) < 3):
            await discord_toparla()


async def pinger() -> None:
    """Mini gösterge açıkken 5 sn'de bir Discord ve Roblox'a TCP gecikmesi (sadece bağlan-kapat)."""
    while True:
        await asyncio.sleep(5)
        if not (MINI and MINI.visible):
            continue
        for app, host in (("discord", "gateway.discord.gg"), ("roblox", "www.roblox.com")):
            try:
                ms = await _connect_ms((await resolve(host))[0])
            except Exception:
                ms = 9e9
            PING[app].append(None if ms >= 9e9 else max(1, round(ms)))


# ----------------------------------------------------------------------------- engelli site uyarısı (5)
class _DNSCE(ctypes.Structure):
    pass


_DNSCE._fields_ = [("pNext", ctypes.POINTER(_DNSCE)), ("pszName", ctypes.c_void_p),
                   ("wType", ctypes.c_ushort), ("wDataLength", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong)]

SITE_ALERTS: list[dict] = []
_site_seen: dict[str, float] = {}
# Windows 11 26H2'de DNS önbelleğini sadece yönetici okuyabiliyor. Yönetici izniyle çalışan küçük yardımcı
# (RaiEdition.exe --dns-yardimci, Görev Zamanlayıcı'da) sadece site adlarını buraya yollar.
DNS_PUSH: dict = {"t": 0.0, "names": set()}
DNS_TASK = "RaiEdition DNS Yardimci"
# Hiç engellenmeyen, sürekli sorgulanan altyapı adresleri: denemeye gerek yok.
SKIP_DOMAINS = {
    "microsoft.com", "windows.com", "windowsupdate.com", "msftconnecttest.com", "msftncsi.com", "live.com", "office.com",
    "office.net", "office365.com", "bing.com", "bing.net", "msn.com", "azure.com", "azureedge.net", "azurefd.net",
    "trafficmanager.net", "msedge.net", "microsoftonline.com", "sharepoint.com", "onedrive.com", "skype.com", "xboxlive.com",
    "akamai.net", "akamaiedge.net", "akamaized.net", "edgekey.net", "edgesuite.net", "cloudfront.net", "amazonaws.com",
    "google.com", "googleapis.com", "gstatic.com", "googleusercontent.com", "googlevideo.com", "doubleclick.net",
    "google-analytics.com", "googletagmanager.com", "youtube.com", "ytimg.com", "apple.com", "icloud.com", "digicert.com",
    "letsencrypt.org", "lencr.org", "sectigo.com", "globalsign.com", "riotgames.com", "riotcdn.net", "pvp.net",
    "steampowered.com", "steamcommunity.com", "steamstatic.com", "spotify.com", "scdn.co", "spotifycdn.com", "nvidia.com",
    "github.com", "githubusercontent.com", "anthropic.com", "claude.ai", "cloudflare.com", "cloudflare-dns.com",
}
_SLD = {"com", "net", "org", "gov", "edu", "co", "gen", "web", "bel", "k12", "av", "dr", "biz", "info", "tv", "ac", "or", "ne"}


_dns_direct = {"ok": False}  # köprünün kendisi önbelleği okuyabiliyor mu (yönetici değilse hayır)


def dns_cache_names() -> set[str]:
    """Windows DNS önbelleğindeki adlar (son açılan siteler). Sadece adlar; içerik yok."""
    names = _dns_names()
    _dns_direct["ok"] = bool(names)
    return names


def _dns_names() -> set[str]:
    names: set[str] = set()
    try:
        dnsapi = ctypes.windll.dnsapi
        dnsapi.DnsFree.argtypes = [ctypes.c_void_p, ctypes.c_int]
        head = ctypes.POINTER(_DNSCE)()
        if not dnsapi.DnsGetCacheDataTable(ctypes.byref(head)):
            return names
        p = head
        while p:
            e = p.contents
            nxt = e.pNext
            if e.pszName:
                if e.wType in (1, 5, 28):
                    names.add(ctypes.wstring_at(e.pszName).lower().rstrip("."))
                dnsapi.DnsFree(e.pszName, 0)
            dnsapi.DnsFree(ctypes.cast(p, ctypes.c_void_p), 0)
            p = nxt
    except Exception as ex:
        log.warning("dns önbelleği okunamadı: %s", ex)
    return names


def reg_domain(name: str) -> str | None:
    """'i.imgur.com' -> 'imgur.com', 'www.eksi.com.tr' -> 'eksi.com.tr'."""
    if not name or "." not in name or name.endswith((".local", ".lan", ".arpa", ".home", ".localdomain", ".internal")):
        return None
    labels = name.split(".")
    if len(labels) >= 3 and labels[-2] in _SLD and len(labels[-1]) == 2:
        d = ".".join(labels[-3:])
    else:
        d = ".".join(labels[-2:])
    return d if DOMAIN_RE.match(d) else None


def _covered(d: str) -> bool:
    known = DISCORD_DOMAINS + ROBLOX_DOMAINS + list(CONFIG.get("sites", [])) + list(CONFIG.get("ignored", []))
    return d in SKIP_DOMAINS or any(d == k or d.endswith("." + k) for k in known)


def _direct_ok(domain: str) -> bool:
    for host in (domain, "www." + domain):
        try:
            ip = socket.gethostbyname(host)
            with socket.create_connection((ip, 443), timeout=4) as raw:
                with _ssl_ctx().wrap_socket(raw, server_hostname=host):
                    return True
        except Exception:
            continue
    return False


def add_alert(d: str, ms: int | None) -> None:
    if any(a["domain"] == d for a in SITE_ALERTS) or _covered(d):
        return
    SITE_ALERTS.append({"domain": d, "ms": ms, "t": time.time()})
    event("warn", f"Engelli site fark edildi · {d} · köprüyle açılıyor")
    notify("warn", f"{d} engelli", f"Köprüyle {ms} ms'de açılıyor. Siteler listesine ekleyeyim mi?",
           [("EKLE", f"site_add:{d}"), ("YOK SAY", f"site_ignore:{d}")])


async def site_watch() -> None:
    """30 sn'de bir DNS önbelleğindeki yeni siteleri bir kez dener: normalde açılmıyor ama köprüyle açılıyorsa sorar."""
    await asyncio.sleep(20)
    sem = asyncio.Semaphore(4)

    async def check(d: str) -> None:
        async with sem:
            res = await site_probe(d)
            if res["blocked"] and res["ok"]:
                await asyncio.sleep(3)  # anlık bir kopma mı? normal yolu bir kez daha dene
                if not await asyncio.to_thread(_direct_ok, d):
                    add_alert(d, res["ms"])

    while True:
        if CONFIG.get("site_watch", True):
            now = time.time()
            for k in [k for k, t in _site_seen.items() if now - t > 86400]:
                del _site_seen[k]
            names = await asyncio.to_thread(dns_cache_names)
            if not names and now - DNS_PUSH["t"] < 90:
                names = set(DNS_PUSH["names"])
            todo = []
            for n in names:
                d = reg_domain(n)
                if d and d not in _site_seen and not _covered(d):
                    todo.append(d)
                    _site_seen[d] = now
            todo = sorted(set(todo))
            for d in todo[12:]:  # sınır: tur başına 12 site; kalanlar sonraki turda
                _site_seen.pop(d, None)
            await asyncio.gather(*(check(d) for d in todo[:12]))
        await asyncio.sleep(30)


def dns_helper_loop() -> None:
    """--dns-yardimci: yönetici izniyle çalışır, 30 sn'de bir DNS önbelleğindeki adları köprüye yollar. Başka bir şey yapmaz."""
    while True:
        names = sorted(dns_cache_names())[:3000]
        if names:
            _ask_running("/api/dns", {"names": names}, quiet=True)
        time.sleep(30)


# Yardımcı betik. C:\Program Files\RaiEdition'a yazılır: orayı yönetici olmayan programlar değiştiremez,
# böylece yönetici izniyle çalışan betiğe başka bir program kod sokamaz. Sadece site adlarını yollar.
DNS_HELPER_PS = r"""# RaiEdition Köprü · DNS yardımcısı: 30 sn'de bir DNS önbelleğindeki SİTE ADLARINI köprüye yollar. Başka bir şey yapmaz.
$ErrorActionPreference = 'SilentlyContinue'
while ($true) {
    $n = @(Get-DnsClientCache | ForEach-Object { $_.Entry } | Sort-Object -Unique | Select-Object -First 3000)
    if ($n.Count -gt 0) {
        try {
            $body = ConvertTo-Json -Compress -InputObject @{ names = $n }
            Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8880/api/dns' -Headers @{ 'X-Rai' = '1' } `
                -ContentType 'application/json' -Body $body -TimeoutSec 10 | Out-Null
        } catch { }
    }
    Start-Sleep -Seconds 30
}
"""


def install_dns_helper() -> bool:
    """Görev Zamanlayıcı'ya yönetici izniyle açılışta çalışan yardımcıyı ekler. Windows izin penceresi (UAC) çıkar."""
    import base64
    script_b64 = base64.b64encode(DNS_HELPER_PS.encode("utf-8")).decode()
    ps = (f"Stop-ScheduledTask -TaskName '{DNS_TASK}' -ErrorAction SilentlyContinue;"
          "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*--dns-yardimci*' -or $_.CommandLine -like '*dns-yardimci.ps1*' }"
          " | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue };"
          "$d=Join-Path $env:ProgramFiles 'RaiEdition'; New-Item -ItemType Directory -Force $d | Out-Null;"
          "$f=Join-Path $d 'dns-yardimci.ps1';"
          f"[IO.File]::WriteAllText($f,[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{script_b64}')),(New-Object Text.UTF8Encoding $true));"
          "$a=New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File \"'+$f+'\"');"
          "$t=New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME;"
          "$p=New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest;"
          "$s=New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden;"
          f"Register-ScheduledTask -TaskName '{DNS_TASK}' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null;"
          f"Start-ScheduledTask -TaskName '{DNS_TASK}'")
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    r = ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe",
                                            f"-NoProfile -WindowStyle Hidden -EncodedCommand {enc}", None, 0)
    return r > 32


# ----------------------------------------------------------------------------- Discord
def discord_exe() -> Path | None:
    root = Path(os.environ["LOCALAPPDATA"]) / "Discord"
    apps = sorted(root.glob("app-*"), key=lambda p: [int(x) for x in p.name[4:].split(".") if x.isdigit()])
    for app in reversed(apps):
        exe = app / "Discord.exe"
        if exe.exists():
            return exe
    return None


_proc_cache: dict = {"t": 0.0, "names": set()}


class _PE32(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong), ("th32ProcessID", ctypes.c_ulong),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", ctypes.c_ulong),
                ("cntThreads", ctypes.c_ulong), ("th32ParentProcessID", ctypes.c_ulong),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_ulong),
                ("szExeFile", ctypes.c_wchar * 260)]


def _running(image: str) -> bool:
    """Process check via one in-process snapshot (no child process), cached for 3 s."""
    now = time.time()
    if now - _proc_cache["t"] > 3:
        names: set[str] = set()
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)
        if snap and snap != ctypes.c_void_p(-1).value:
            pe = _PE32()
            pe.dwSize = ctypes.sizeof(_PE32)
            ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(pe))
            while ok:
                names.add(pe.szExeFile.lower())
                ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
            k32.CloseHandle(ctypes.c_void_p(snap))
        _proc_cache["t"], _proc_cache["names"] = now, names
    return image.lower() in _proc_cache["names"]


def discord_running() -> bool:
    return _running("Discord.exe")


def stop_discord() -> None:
    subprocess.run(["taskkill", "/F", "/IM", "Discord.exe"], capture_output=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def start_discord() -> bool:
    exe = discord_exe()
    if not exe:
        return False
    stop_discord()
    time.sleep(1.0)
    proxy = f"http://{HOST}:{PROXY_PORT}"
    # Chromium kısmı --proxy-server'ı, Rust güncelleyici ise HTTPS_PROXY'yi dinler.
    # Değişkenler yalnızca bu sürece verilir; sistemin geri kalanı etkilenmez.
    env = {**os.environ, "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "ALL_PROXY": proxy,
           "NO_PROXY": "localhost,127.0.0.1"}
    subprocess.Popen([str(exe), f"--proxy-server={proxy}", "--proxy-bypass-list=<-loopback>"],
                     cwd=str(exe.parent), env=env, creationflags=subprocess.DETACHED_PROCESS)
    return True


# ----------------------------------------------------------------------------- Roblox
def roblox_exe() -> Path | None:
    roots = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Roblox" / "Versions",
             Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Roblox" / "Versions",
             Path(os.environ["LOCALAPPDATA"]) / "Roblox" / "Versions"]
    found = [e for r in roots if r.exists() for e in r.glob("*/RobloxPlayerBeta.exe")]
    return max(found, key=lambda e: e.stat().st_mtime) if found else None


def roblox_running() -> bool:
    return _running("RobloxPlayerBeta.exe")


def stop_roblox() -> None:
    subprocess.run(["taskkill", "/F", "/IM", "RobloxPlayerBeta.exe"], capture_output=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def start_roblox() -> bool:
    exe = roblox_exe()
    if not exe:
        return False
    stop_roblox()
    time.sleep(1.0)
    proxy = f"http://{HOST}:{PROXY_PORT}"
    # Yalnızca bu sürece verilen proxy değişkenleri; oyun içi UDP trafiği doğrudan gider.
    env = {**os.environ, "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "ALL_PROXY": proxy,
           "NO_PROXY": "localhost,127.0.0.1"}
    subprocess.Popen([str(exe), "--app"], cwd=str(exe.parent), env=env,
                     creationflags=subprocess.DETACHED_PROCESS)
    return True


# ----------------------------------------------------------------------------- uygulamalar (4)
LAUNCHED: set[str] = set()  # bu oturumda köprüyle açılan programların exe adları
_found_cache: dict = {"t": 0.0, "items": []}


def _proxy_env() -> dict:
    proxy = f"http://{HOST}:{PROXY_PORT}"
    return {**os.environ, "HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "ALL_PROXY": proxy, "NO_PROXY": "localhost,127.0.0.1"}


def _ver_key(p: Path) -> list[int]:
    return [int(x) for x in p.name[4:].split(".") if x.isdigit()]


def app_exe(path: str) -> Path | None:
    """Kayıtlı yolun bugünkü exe'si. Squirrel uygulamalarında (app-1.2.3 klasörü) en yeni sürümü bulur."""
    p = Path(os.path.expandvars(path))
    m = re.match(r"^(.*)[\\/]app-[\d.]+[\\/]([^\\/]+)$", str(p), re.I)
    if m:
        for d in sorted(Path(m.group(1)).glob("app-*"), key=_ver_key, reverse=True):
            if (d / m.group(2)).exists():
                return d / m.group(2)
    return p if p.exists() else None


def _is_chromium(exe: Path) -> bool:
    d = exe.parent
    return any((d / f).exists() for f in ("resources/app.asar", "chrome_100_percent.pak", "resources.pak", "v8_context_snapshot.bin"))


def _short_path(path: str) -> str:
    for var in ("LOCALAPPDATA", "APPDATA", "ProgramFiles(x86)", "ProgramFiles", "USERPROFILE"):
        v = os.environ.get(var)
        if v and path.lower().startswith(v.lower()):
            return f"%{var}%" + path[len(v):]
    return path


def stop_app(exe: Path) -> None:
    subprocess.run(["taskkill", "/F", "/IM", exe.name], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


# ---- Python botları: discord.py / aiohttp doğrudan bağlanınca sahte DNS'e düşüp "self-signed certificate"
# hatası alır. Köprü botu kendi proxy'siyle açar; aiohttp'nin proxy'yi okuması için küçük bir sitecustomize eklenir.
BOTS: dict[str, subprocess.Popen] = {}
SCRIPT_EXT = (".py", ".pyw")
PYHOOK = r'''# RaiEdition Köprü · Python kancası (kullanıcı PYTHONPATH'ine eklenir, köprü her açılışta yeniler).
# Türkiye'de discord.com sahte DNS'e düştüğü için Python programları "self-signed certificate" /
# "CERTIFICATE_VERIFY_FAILED" hatası alır. Bu dosya SADECE Discord adreslerine giden aiohttp (discord.py,
# nextcord, hikari...) ve requests bağlantılarını köprüye (127.0.0.1:8881) yönlendirir. Diğer her şey doğrudan gider.
# Kütüphaneler ancak program onları içe aktarınca yamalanır; başka programlar yavaşlamaz.
import sys as _sys

_P = "http://127.0.0.1:8881"
_D = ("discord.com", "discord.gg", "discordapp.com", "discordapp.net", "discord.media", "discordcdn.com",
      "discord.dev", "discordstatus.com", "dis.gd", "discord.new", "discord.gift")


def _rai_match(host):
    h = (host or "").lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in _D)


def _rai_aiohttp(m):
    CS = m.ClientSession
    if getattr(CS, "_rai", False):
        return
    orig = CS._request

    def _request(self, method, str_or_url, *a, **kw):
        if kw.get("proxy") is None:
            try:
                from yarl import URL
                u = URL(str(str_or_url))
                base = getattr(self, "_base_url", None)
                if not u.is_absolute() and base is not None:
                    u = base.join(u)
                if _rai_match(u.host):
                    kw["proxy"] = _P
            except Exception:
                pass
        return orig(self, method, str_or_url, *a, **kw)

    CS._request = _request
    CS._rai = True


def _rai_requests(m):
    S = m.Session
    if getattr(S, "_rai", False):
        return
    orig = S.request

    def request(self, method, url, *a, **kw):
        if not kw.get("proxies") and not a[9:10]:
            try:
                from urllib.parse import urlsplit
                if _rai_match(urlsplit(str(url)).hostname):
                    kw["proxies"] = {"http": _P, "https": _P}
            except Exception:
                pass
        return orig(self, method, url, *a, **kw)

    S.request = request
    S._rai = True


_RAI_CA = []


def _rai_ca():
    # Windows kök sertifikaları ancak gerektikçe indirir; Python bunu tetikleyemez ve bazı sitelerde
    # "unable to get local issuer certificate" der. certifi (yoksa köprünün kopyası) eksikleri tamamlar.
    if not _RAI_CA:
        p = None
        try:
            import certifi
            p = certifi.where()
        except Exception:
            import os
            q = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cacert.pem")
            p = q if os.path.exists(q) else None
        _RAI_CA.append(p)
    return _RAI_CA[0]


def _rai_ssl(m):
    C = m.SSLContext
    if getattr(C, "_rai", False):
        return
    orig = C.load_default_certs

    def load_default_certs(self, purpose=m.Purpose.SERVER_AUTH):
        orig(self, purpose)
        if purpose == m.Purpose.SERVER_AUTH:
            try:
                ca = _rai_ca()
                if ca:
                    self.load_verify_locations(ca)
            except Exception:
                pass

    C.load_default_certs = load_default_certs
    C._rai = True


_RAI_PATCH = {"aiohttp.client": _rai_aiohttp, "requests.sessions": _rai_requests, "ssl": _rai_ssl}


class _RaiFinder:
    """aiohttp/requests yüklendiği anda yamayı uygular (önceden hiçbir şey içe aktarılmaz)."""
    @staticmethod
    def find_spec(name, path=None, target=None):
        fn = _RAI_PATCH.get(name)
        if fn is None:
            return None
        from importlib.machinery import PathFinder
        spec = PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        loader, run = spec.loader, spec.loader.exec_module

        def exec_module(module):
            run(module)
            try:
                fn(module)
            except Exception:
                pass
        try:
            loader.exec_module = exec_module
        except Exception:
            pass
        return spec


if not any(type(f).__name__ == "_RaiFinder" or f is _RaiFinder for f in _sys.meta_path):
    _sys.meta_path.insert(0, _RaiFinder)
    for _n, _f in _RAI_PATCH.items():  # zaten yüklüyse hemen yamala
        if _n in _sys.modules:
            try:
                _f(_sys.modules[_n])
            except Exception:
                pass
'''


def _pyhook_dir() -> Path:
    d = BASE / "pyyama"
    f = d / "sitecustomize.py"
    try:
        hook = PYHOOK.replace("127.0.0.1:8881", f"{HOST}:{PROXY_PORT}")  # port ayardan
        if not f.exists() or f.read_text(encoding="utf-8") != hook:
            d.mkdir(exist_ok=True)
            f.write_text(hook, encoding="utf-8")
        # certifi'si olmayan Python'lar için kök sertifika kopyası (exe'nin içinde gelir)
        src = RES / "cacert.pem"
        if not src.exists():
            try:
                import certifi
                src = Path(certifi.where())
            except ImportError:
                src = None
        pem = d / "cacert.pem"
        if src and src.exists() and (not pem.exists() or pem.stat().st_size != src.stat().st_size):
            pem.write_bytes(src.read_bytes())
    except OSError as e:
        log.warning("pyyama yazılamadı: %s", e)
    return d


ENV_KEY = "Environment"


def ensure_pythonpath(on: bool = True) -> bool:
    """Kullanıcının PYTHONPATH'ine pyyama klasörünü ekler (ya da çıkarır). Sadece bu kullanıcı; yönetici gerekmez.
    Yeni açılan her Python programı kancayı alır; açık terminallerin bir kez kapatılıp açılması gerekir."""
    d = str(_pyhook_dir()) if on else str(BASE / "pyyama")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
            try:
                cur, typ = winreg.QueryValueEx(k, "PYTHONPATH")
            except OSError:
                cur, typ = "", winreg.REG_EXPAND_SZ
            parts = [p for p in cur.split(os.pathsep) if p and Path(p).name.lower() != "pyyama"]
            new = os.pathsep.join(([d] if on else []) + parts)
            if new == cur:
                return False
            if new:
                winreg.SetValueEx(k, "PYTHONPATH", 0, typ, new)
            else:
                winreg.DeleteValue(k, "PYTHONPATH")
        # açık programlara (Gezgin, yeni terminaller) ortamın değiştiğini bildir
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 3000, None)
        return True
    except OSError as e:
        log.warning("PYTHONPATH ayarlanamadı: %s", e)
        return False


def find_python(script: Path, windowless: bool) -> str | None:
    """Botun kendi sanal ortamı varsa onu, yoksa bilgisayardaki Python'u bulur."""
    exe = "pythonw.exe" if windowless else "python.exe"
    for d in (script.parent, script.parent.parent):
        for venv in (".venv", "venv", "env"):
            p = d / venv / "Scripts" / exe
            if p.exists():
                return str(p)
    import shutil
    roots = sorted(Path(os.environ.get("LOCALAPPDATA", "")).glob("Python/pythoncore-3*/" + exe), reverse=True)
    roots += sorted(Path(os.environ.get("LOCALAPPDATA", "")).glob("Programs/Python/Python3*/" + exe), reverse=True)
    if roots:
        return str(roots[0])
    w = shutil.which(exe) or shutil.which("py")
    if w and "WindowsApps" not in w:
        return w
    if not FROZEN:
        return str(Path(sys.executable).with_name(exe))
    return None


def start_bot(a: dict, script: Path) -> bool:
    old = BOTS.pop(a["id"], None)
    if old and old.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(old.pid)], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        time.sleep(0.5)
    windowless = script.suffix.lower() == ".pyw"
    py = find_python(script, windowless)
    if not py:
        log.warning("bot için Python bulunamadı: %s", script)
        return False
    hook = str(_pyhook_dir())
    rest = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != hook]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": os.pathsep.join([hook] + rest)}
    args = [py, str(script)] if not py.lower().endswith("py.exe") else [py, "-3", str(script)]
    flags = subprocess.CREATE_NO_WINDOW if windowless else subprocess.CREATE_NEW_CONSOLE  # botun çıktısı kendi penceresinde
    BOTS[a["id"]] = subprocess.Popen(args, cwd=str(script.parent), env=env, creationflags=flags)
    return True


def start_app(a: dict) -> bool:
    exe = app_exe(a["path"])
    if not exe:
        return False
    if exe.suffix.lower() in SCRIPT_EXT:
        return start_bot(a, exe)
    if _running(exe.name):
        stop_app(exe)
        time.sleep(1.0)
    args = [str(exe)]
    if _is_chromium(exe):  # Electron/Chromium programları sadece bu bayrağı dinler
        args += [f"--proxy-server=http://{HOST}:{PROXY_PORT}", "--proxy-bypass-list=<-loopback>"]
    subprocess.Popen(args, cwd=str(exe.parent), env=_proxy_env(), creationflags=subprocess.DETACHED_PROCESS)
    LAUNCHED.add(exe.name.lower())
    return True


def found_apps() -> list[dict]:
    if time.time() - _found_cache["t"] > 60:
        have = {os.path.expandvars(a["path"]).lower() for a in CONFIG.get("apps", [])}
        items = []
        for name, raw in KNOWN_APPS:
            exe = app_exe(raw)
            if exe and str(exe).lower() not in have and os.path.expandvars(raw).lower() not in have:
                items.append({"name": name, "path": os.path.expandvars(raw)})
        _found_cache.update(t=time.time(), items=items)
    return _found_cache["items"]


def apps_status() -> list[dict]:
    out = []
    for a in CONFIG.get("apps", []):
        exe = app_exe(a["path"])
        bot = a["path"].lower().endswith(SCRIPT_EXT)
        if bot:
            p = BOTS.get(a["id"])
            run = bridged = bool(p and p.poll() is None)
        else:
            run = bool(exe and _running(exe.name))
            bridged = run and exe.name.lower() in LAUNCHED
        out.append({"id": a["id"], "name": a["name"], "path": _short_path(str(exe or os.path.expandvars(a["path"]))),
                    "exists": bool(exe), "running": run, "bridged": bridged, "bot": bot,
                    "chromium": bool(exe and not bot and _is_chromium(exe))})
    return out


class _OFN(ctypes.Structure):
    _fields_ = [("lStructSize", ctypes.c_ulong), ("hwndOwner", ctypes.c_void_p), ("hInstance", ctypes.c_void_p),
                ("lpstrFilter", ctypes.c_wchar_p), ("lpstrCustomFilter", ctypes.c_wchar_p), ("nMaxCustFilter", ctypes.c_ulong),
                ("nFilterIndex", ctypes.c_ulong), ("lpstrFile", ctypes.c_wchar_p), ("nMaxFile", ctypes.c_ulong),
                ("lpstrFileTitle", ctypes.c_wchar_p), ("nMaxFileTitle", ctypes.c_ulong), ("lpstrInitialDir", ctypes.c_wchar_p),
                ("lpstrTitle", ctypes.c_wchar_p), ("Flags", ctypes.c_ulong), ("nFileOffset", ctypes.c_ushort),
                ("nFileExtension", ctypes.c_ushort), ("lpstrDefExt", ctypes.c_wchar_p), ("lCustData", ctypes.c_void_p),
                ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", ctypes.c_wchar_p), ("pvReserved", ctypes.c_void_p),
                ("dwReserved", ctypes.c_ulong), ("FlagsEx", ctypes.c_ulong)]


def pick_exe() -> str | None:
    """Windows'un kendi 'Aç' penceresi; paneli sahip alır ki önde açılsın."""
    ctypes.windll.ole32.CoInitializeEx(None, 2)  # açılış penceresi COM ister (STA)
    buf = ctypes.create_unicode_buffer(1024)
    fs = "Programlar ve Python botları (*.exe, *.py)\0*.exe;*.py;*.pyw\0\0"
    flt = (ctypes.c_wchar * len(fs))(*fs)
    ofn = _OFN()
    ofn.lStructSize = ctypes.sizeof(_OFN)
    ofn.hwndOwner = ctypes.windll.user32.GetForegroundWindow()
    ofn.lpstrFilter = ctypes.cast(flt, ctypes.c_wchar_p)
    ofn.lpstrFile = ctypes.cast(buf, ctypes.c_wchar_p)
    ofn.nMaxFile = 1024
    ofn.lpstrTitle = "Köprüyle açılacak programı seç"
    ofn.lpstrInitialDir = os.environ.get("LOCALAPPDATA")
    ofn.Flags = 0x00001000 | 0x00000800 | 0x00080000 | 0x00000008  # FILEMUSTEXIST | PATHMUSTEXIST | EXPLORER | NOCHANGEDIR
    if ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
        return buf.value
    return None


def _desktop() -> Path:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            return Path(os.path.expandvars(winreg.QueryValueEx(k, "Desktop")[0]))
    except OSError:
        return Path(os.environ["USERPROFILE"]) / "Desktop"


def make_shortcut(lnk: Path, target: str, args: str, icon: str, workdir: str) -> bool:
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:RAI_L);$s.TargetPath=$env:RAI_T;"
          "$s.Arguments=$env:RAI_A;$s.WorkingDirectory=$env:RAI_W;$s.IconLocation=$env:RAI_I;$s.Save()")
    env = {**os.environ, "RAI_L": str(lnk), "RAI_T": target, "RAI_A": args, "RAI_W": workdir, "RAI_I": icon}
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env, capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    return r.returncode == 0 and lnk.exists()


def _self_launch(extra: str) -> tuple[str, str]:
    """Kısayol hedefi: exe ise kendisi, değilse pythonw + kopru.py."""
    if FROZEN:
        return sys.executable, extra
    return str(Path(sys.executable).with_name("pythonw.exe")), f'"{BASE / "kopru.py"}" {extra}'


def app_shortcut(app_id: str) -> tuple[bool, str]:
    if app_id == "discord":
        name, exe = "Discord", discord_exe()
    elif app_id == "roblox":
        name, exe = "Roblox", roblox_exe()
    else:
        a = next((x for x in CONFIG.get("apps", []) if x["id"] == app_id), None)
        if not a:
            return False, ""
        name, exe = a["name"], app_exe(a["path"])
    target, args = _self_launch(f"--ac {app_id}")
    lnk = _desktop() / f"{name} (RaiEdition).lnk"
    ok = make_shortcut(lnk, target, args, f"{exe},0" if exe else f"{target},0", str(BASE))
    return ok, lnk.name


# ----------------------------------------------------------------------------- autostart
def _launcher_cmd() -> str:
    if FROZEN:
        return f'"{sys.executable}" --arka-plan'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pyw}" "{BASE / "kopru.py"}" --arka-plan'


def autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
    except OSError:
        return False


def set_autostart(on: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, _launcher_cmd())
            try:  # Discord'un kendi açılış kaydı proxy'siz açar; köprü onun yerine açar
                winreg.DeleteValue(k, "Discord")
            except OSError:
                pass
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except OSError:
                pass


# ----------------------------------------------------------------------------- browser (PAC)
DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


def clean_domain(raw: str) -> str | None:
    """'https://www.Example.com/path' -> 'example.com'; None if it is not a plain domain."""
    d = (raw or "").strip().lower()
    d = re.sub(r"^[a-z]+://", "", d).split("/")[0].split("?")[0].split(":")[0].strip(".")
    if d.startswith("www."):
        d = d[4:]
    return d if DOMAIN_RE.match(d) else None


def pac_script() -> bytes:
    domains = DISCORD_DOMAINS + ROBLOX_DOMAINS + list(CONFIG.get("sites", []))
    conds = " ||\n      ".join(f'dnsDomainIs(host, ".{d}") || host == "{d}"' for d in domains)
    return (
        "function FindProxyForURL(url, host) {\n"
        "  host = host.toLowerCase();\n"
        "  var tls = url.substring(0, 6) == \"https:\" || url.substring(0, 4) == \"wss:\";\n"
        f"  if (tls && (\n      {conds}\n  )) return \"PROXY {HOST}:{PROXY_PORT}; DIRECT\";\n"
        "  return \"DIRECT\";\n}\n"
    ).encode()


def _inet_refresh() -> None:
    wininet = ctypes.windll.wininet
    wininet.InternetSetOptionW(None, 39, None, 0)  # INTERNET_OPTION_SETTINGS_CHANGED
    wininet.InternetSetOptionW(None, 37, None, 0)  # INTERNET_OPTION_REFRESH


def _pac_value() -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_KEY) as k:
            return winreg.QueryValueEx(k, "AutoConfigURL")[0]
    except OSError:
        return None


def browser_enabled() -> bool:
    return (_pac_value() or "").startswith(PAC_URL)


def set_browser(on: bool) -> None:
    """Point Windows' automatic proxy script at the bridge. A new ?v= makes browsers re-read the list."""
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_KEY, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
        if on:
            CONFIG["pac_rev"] = int(CONFIG.get("pac_rev", 0)) + 1
            save_config()
            winreg.SetValueEx(k, "AutoConfigURL", 0, winreg.REG_SZ, f"{PAC_URL}?v={CONFIG['pac_rev']}")
        elif browser_enabled():
            try:
                winreg.DeleteValue(k, "AutoConfigURL")
            except OSError:
                pass
    _inet_refresh()


async def site_probe(domain: str) -> dict:
    """Is the site blocked without the bridge, and does the bridge get through?"""
    def direct() -> bool:
        try:
            ip = socket.gethostbyname(domain)
            with socket.create_connection((ip, 443), timeout=4) as raw:
                with _ssl_ctx().wrap_socket(raw, server_hostname=domain):
                    return True
        except Exception:
            return False

    async def through() -> dict:
        res = await tls_probe(domain)
        if not res["ok"]:
            www = await tls_probe("www." + domain)
            if www["ok"]:
                res = www
        return res

    plain, via = await asyncio.gather(asyncio.to_thread(direct), through())
    return {"domain": domain, "ok": via["ok"], "ms": via["ms"], "blocked": not plain, "status": via["status"]}


# ----------------------------------------------------------------------------- sorun giderme (6)
class _PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def _self_usage() -> tuple[int, float]:
    """(bellek MB, işlemci %) — 0,5 sn ölçüm."""
    k32, h = ctypes.windll.kernel32, ctypes.c_void_p(-1)  # GetCurrentProcess sözde tanıtıcısı (64 bit)
    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb)

    def cpu() -> int:
        c, e, kt, ut = (ctypes.c_ulonglong() for _ in range(4))
        k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut))
        return kt.value + ut.value
    a, t = cpu(), time.perf_counter()
    time.sleep(0.5)
    used = (cpu() - a) / 1e7 / (time.perf_counter() - t) / (os.cpu_count() or 1) * 100
    return round(pmc.WorkingSetSize / 1048576), round(used, 1)


def _discord_cmdlines() -> list[str]:
    """Ana Discord sürecinin komut satırı (köprüyle açıldıysa --proxy-server içerir)."""
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              "(Get-CimInstance Win32_Process -Filter \"Name='Discord.exe'\").CommandLine"],
                             capture_output=True, text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW).stdout
        return [l for l in out.splitlines() if l.strip() and "--type=" not in l]
    except Exception:
        return []


def _discord_run_entry() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "Discord")
            return True
    except OSError:
        return False


def _antivirus() -> str:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              "(Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntiVirusProduct).displayName"],
                             capture_output=True, text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW).stdout
        names = [n.strip() for n in out.splitlines() if n.strip()]
        return ", ".join(dict.fromkeys(names)) or "bulunamadı"
    except Exception:
        return "bilinmiyor"


def _sys_proxy() -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_KEY) as k:
            if winreg.QueryValueEx(k, "ProxyEnable")[0]:
                return winreg.QueryValueEx(k, "ProxyServer")[0]
    except OSError:
        pass
    return None


def _c(cid: str, name: str, state: str, detail: str, ms: str = "", fix: str | None = None, fix_label: str = "") -> dict:
    return {"id": cid, "name": name, "state": state, "detail": detail, "ms": ms, "fix": fix, "fix_label": fix_label}


async def diagnose() -> dict:
    """11 kontrol. state: ok | warn | bad | info. fix: tek tıkla düzeltme kimliği."""
    t0 = time.perf_counter()
    usage = asyncio.create_task(asyncio.to_thread(_self_usage))
    av = asyncio.create_task(asyncio.to_thread(_antivirus))
    dcl = asyncio.create_task(asyncio.to_thread(_discord_cmdlines))
    out: list[dict] = []

    # 1 portlar
    up_ui, up_px = await asyncio.gather(port_alive(UI_PORT), port_alive(PROXY_PORT))
    if up_ui and up_px:
        out.append(_c("ports", "Köprü portları", "ok", f"panel {UI_PORT} · proxy {PROXY_PORT} · ikisi de dinliyor", "✓"))
    else:
        down = " · ".join(n for n, u in (("panel", up_ui), ("proxy", up_px)) if not u)
        out.append(_c("ports", "Köprü portu düşmüş", "bad", f"{down} dinlemiyor", fix="ports", fix_label="YENİDEN AÇ"))

    # 2 internet
    ip = await asyncio.to_thread(_local_ip)
    net_ms = await _connect_ms("1.1.1.1")
    if not ip:
        out.append(_c("net", "İnternet yok", "bad", "ağ bağlantısı görünmüyor · modemi ya da Wi-Fi'ı kontrol et"))
    elif net_ms >= 9e9:
        out.append(_c("net", "İnternete çıkılamıyor", "bad", f"{ip} · 1.1.1.1'e ulaşılamadı"))
    else:
        out.append(_c("net", "İnternet bağlantısı", "ok", f"yerel {ip}", f"{round(net_ms)} ms"))

    # 3 şifreli DNS
    t = time.perf_counter()
    doh = await asyncio.gather(*(asyncio.to_thread(_doh_one, u, "discord.com") for u in DOH_ENDPOINTS))
    good = [i for i, (ips, _) in enumerate(doh) if ips]
    dns_ms = round((time.perf_counter() - t) * 1000)
    if good:
        names = " · ".join(("1.1.1.1", "8.8.8.8")[i] for i in good)
        out.append(_c("dns", "Şifreli DNS", "ok" if len(good) == 2 else "warn", names + ("" if len(good) == 2 else " · biri cevap vermedi"),
                      f"{dns_ms} ms", None if len(good) == 2 else "dns", "" if len(good) == 2 else "TAZELE"))
    else:
        out.append(_c("dns", "Şifreli DNS çalışmıyor", "bad", "1.1.1.1 ve 8.8.8.8 cevap vermedi", fix="dns", fix_label="TAZELE"))

    # 4 yöntem
    cur = CONFIG["strategy"]
    res = await tls_probe("discord.com", http_path="/api/v9/gateway")
    if res["ok"]:
        out.append(_c("strategy", "Yöntem", "ok", f"{STRAT_NAMES[cur]} çalışıyor", f"{res.get('total') or res['ms']} ms"))
    else:
        items = await scan_strategies()
        best = _best(items)
        detail = f"{STRAT_NAMES[cur]} bu hatta geçmiyor" + (f" · {best['name']} çalışıyor" if best else " · hiçbiri geçmiyor")
        out.append(_c("strategy", "Yöntem çalışmıyor", "bad", detail, fix="strategy" if best else None, fix_label="EN İYİSİNİ SEÇ"))

    # 5 Discord
    exe = discord_exe()
    if not exe:
        out.append(_c("discord", "Discord", "info", "kurulu değil"))
    elif not discord_running():
        out.append(_c("discord", "Discord", "info", "kapalı", fix="discord", fix_label="KÖPRÜYLE AÇ"))
    else:
        cmds = await dcl
        # köprüden geçiyor sayılır: bağlantısı gerçekten köprüde, ya da köprüyle açılmış, ya da sistem PAC ayarı Discord'u köprüye yolluyor
        pac_covers = browser_enabled()
        bridged = DC["gw"] > 0 or DC["voice"] > 0 or any("--proxy-server" in c for c in cmds) or pac_covers or not cmds
        if DC["gw"] > 0 or DC["voice"] > 0:
            out.append(_c("discord", "Discord", "ok", f"köprüde · {DC['gw']} bağlantı" + (" · seste" if DC["voice"] else ""), "✓"))
        elif not bridged:
            out.append(_c("discord", "Discord köprüsüz açılmış", "warn", "normal kısayoldan açılmış, engele takılır",
                          fix="discord", fix_label="KÖPRÜYLE AÇ"))
        else:
            out.append(_c("discord", "Discord bağlanamıyor", "warn", "köprüyle açık ama sunucuya bağlı değil",
                          fix="discord", fix_label="YENİDEN AÇ"))

    # 6 Discord'un kendi açılış kaydı
    if _discord_run_entry():
        out.append(_c("discord_run", "Discord'un kendi açılış kaydı", "warn", "açılışta köprüsüz başlar",
                      fix="discord_run", fix_label="KALDIR"))
    else:
        out.append(_c("discord_run", "Discord'un kendi açılış kaydı", "ok", "kapalı · köprü açıyor", "✓"))

    # 7 Roblox
    if not roblox_exe():
        out.append(_c("roblox", "Roblox", "info", "kurulu değil"))
    else:
        rb = await tls_probe("www.roblox.com")
        out.append(_c("roblox", "Roblox", "ok" if rb["ok"] else "bad",
                      "kurulu · www.roblox.com erişilebilir" if rb["ok"] else f"erişilemiyor · {rb['status'][:50]}",
                      f"{rb['ms']} ms" if rb["ok"] else ""))

    # 8 tarayıcı (PAC)
    pac = _pac_value()
    if pac and "/proxy.pac" in pac and not pac.startswith(PAC_URL):
        out.append(_c("pac", "Tarayıcı ayarı eski porta bakıyor", "warn", pac[:60], fix="pac", fix_label="DÜZELT"))
    elif pac and pac.startswith(PAC_URL):
        out.append(_c("pac", "Tarayıcı ayarı", "ok", f"açık · {len(CONFIG.get('sites', []))} site", "✓"))
    else:
        out.append(_c("pac", "Tarayıcı ayarı", "info", "kapalı"))

    # 9 sistem proxy'si
    sp = _sys_proxy()
    out.append(_c("sysproxy", "Sistem proxy'si", "warn" if sp else "info",
                  f"açık · {sp} · köprü bunu atlıyor, sorun çıkarsa kapat" if sp else "yok"))

    # 10 antivirüs
    out.append(_c("av", "Antivirüs", "info", await av))

    # 11 köprünün kendisi
    mb, cpu = await usage
    up = round(time.time() - STATS.started)
    out.append(_c("self", "Köprünün kendisi", "info",
                  f"{up // 3600} sa {up % 3600 // 60} dk açık · {mb} MB · %{cpu} işlemci", f"v{VERSION}"))

    good = sum(1 for c in out if c["state"] in ("ok", "info"))
    return {"ok": True, "t": time.time(), "secs": round(time.perf_counter() - t0, 1), "checks": out,
            "good": good, "total": len(out), "problems": len(out) - good,
            "fixable": sum(1 for c in out if c["fix"] and c["state"] in ("warn", "bad"))}


async def diag_fix(fid: str) -> dict:
    if fid == "ports":
        a = await reopen(handle_proxy, PROXY_PORT, "Proxy") if not await port_alive(PROXY_PORT) else True
        b = await reopen(handle_ui, UI_PORT, "Panel") if not await port_alive(UI_PORT) else True
        return {"ok": a and b, "msg": "Portlar yeniden açıldı"}
    if fid == "strategy":
        r = await handle_api("/api/strategies/scan", {"pick": True})
        return {"ok": bool(r.get("ok")), "msg": f"Yöntem: {STRAT_NAMES[CONFIG['strategy']]}"}
    if fid == "discord":
        ok = await asyncio.to_thread(start_discord)
        _proc_cache["t"] = 0
        event("ok" if ok else "bad", "Sorun giderme · Discord köprüyle yeniden açıldı" if ok else "Discord kurulu bulunamadı")
        return {"ok": ok, "msg": "Discord köprüyle açıldı" if ok else "Discord bulunamadı"}
    if fid == "discord_run":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, "Discord")
        except OSError:
            pass
        event("info", "Sorun giderme · Discord'un kendi açılış kaydı kaldırıldı")
        return {"ok": not _discord_run_entry(), "msg": "Discord'un açılış kaydı kaldırıldı"}
    if fid == "pac":
        await asyncio.to_thread(set_browser, True)
        return {"ok": browser_enabled(), "msg": "Tarayıcı ayarı yenilendi"}
    if fid == "dns":
        await tazele("Sorun giderme")
        return {"ok": True, "msg": "DNS tazelendi"}
    return {"ok": False, "msg": "bilinmeyen düzeltme"}


# ----------------------------------------------------------------------------- UI / API
def status() -> dict:
    return {
        "uptime": round(time.time() - STATS.started),
        "active": STATS.active,
        "total": STATS.total,
        "failed": STATS.failed,
        "up": STATS.up,
        "down": STATS.down,
        "lifetime": STATS.lifetime,
        "sessions": STATS.sessions,
        "heals": STATS.heals,
        "rate": list(STATS.history)[-60:],
        "discord": discord_running(),
        "roblox": roblox_running(),
        "roblox_ok": STATS.roblox_ok,
        "roblox_ms": STATS.roblox_ms,
        "test_ok": STATS.last_test_ok,
        "test_ms": STATS.last_test_ms,
        "strategy": CONFIG["strategy"],
        "auto_heal": CONFIG.get("auto_heal", True),
        "launch_discord": CONFIG.get("launch_discord_on_start", True),
        "autostart": autostart_enabled(),
        "browser": browser_enabled(),
        "sites": list(CONFIG.get("sites", [])),
        "heal_discord": CONFIG.get("heal_discord", True),
        "wake_refresh": CONFIG.get("wake_refresh", True),
        "mini": bool(CONFIG.get("mini")),
        "notify": CONFIG.get("notify", True),
        "brand": str(CONFIG.get("brand") or "RaiEdition")[:24],
        "site_watch": CONFIG.get("site_watch", True),
        "dns_ok": time.time() - DNS_PUSH["t"] < 90 or _dns_direct["ok"],
        "strat_names": STRAT_NAMES,
        "strat_scan": {"t": STRAT_SCAN["t"], "items": STRAT_SCAN["items"], "busy": STRAT_SCAN["busy"]},
        "alerts": SITE_ALERTS[:5],
        "apps": apps_status(),
        "found": found_apps(),
        "recent": [r["host"] for r in STATS.recent],
        "events": list(EVENTS)[:30],
    }


SETTING_NAMES = {"auto_heal": "Otomatik yöntem", "launch_discord_on_start": "Açılışta Discord'u başlatma",
                 "heal_discord": "Discord toparlama", "wake_refresh": "Uykudan sonra tazeleme", "mini": "Mini gösterge",
                 "notify": "Bildirimler", "site_watch": "Engelli site uyarısı"}
_ready: dict = {"t": 0.0, "items": []}
_ready_lock = asyncio.Lock()


# ----------------------------------------------------------------------------- mini gösterge (8)
MINI = None  # mini.Mini; tkinter yoksa None kalır
LOOP: asyncio.AbstractEventLoop | None = None


def set_mini(on: bool, quiet: bool = False) -> bool:
    if MINI is None:
        if not quiet:
            event("bad", "Mini gösterge açılamadı · tkinter bulunamadı")
        return False
    CONFIG["mini"] = on
    save_config()
    MINI.post("show" if on else "hide")
    if not quiet:
        event("info", "Mini gösterge " + ("açıldı" if on else "kapatıldı"))
    return True


def notify(kind: str, title: str, body: str, actions: list[tuple[str, str]] | None = None) -> None:
    """(8) RaiEdition bildirimi: mini göstergenin üstünde, panelle aynı tasarımda. Tam ekran oyunda çıkmaz."""
    if not CONFIG.get("notify", True) or MINI is None:
        return
    MINI.post(("toast", {"kind": kind, "title": title, "body": body, "actions": actions or []}))


async def toast_action(aid: str) -> None:
    kind, _, arg = aid.partition(":")
    if kind == "site_add":
        await handle_api("/api/sites/add", {"domain": arg})
    elif kind == "site_ignore":
        await handle_api("/api/alerts/ignore", {"domain": arg})


def _mini_data() -> dict:
    def tail(dq: deque) -> list:
        try:
            return list(dq)
        except RuntimeError:
            return []
    return {"ok": STATS.last_test_ok, "discord": discord_running(), "roblox": roblox_running(),
            "dc": tail(PING["discord"]), "rb": tail(PING["roblox"])}


def _mini_bridge() -> dict:
    def on_loop(fn, *a) -> None:
        if LOOP is not None:
            LOOP.call_soon_threadsafe(fn, *a)

    def restart_discord() -> None:
        if LOOP is not None:
            asyncio.run_coroutine_threadsafe(handle_api("/api/discord/start", {}), LOOP)

    def save_pos(x: int, y: int, small: bool) -> None:
        def do() -> None:
            CONFIG["mini_pos"], CONFIG["mini_small"] = [x, y], small
            save_config()
        on_loop(do)

    return {"data": _mini_data, "restart_discord": restart_discord, "open_panel": open_panel,
            "save_pos": save_pos, "hide": lambda: on_loop(set_mini, False),
            "toggle": lambda: on_loop(lambda: set_mini(not CONFIG.get("mini"))),
            "pos": lambda: CONFIG.get("mini_pos"), "small": lambda: bool(CONFIG.get("mini_small")),
            "log": lambda kind, text: on_loop(event, kind, text),
            "brand": lambda: str(CONFIG.get("brand") or "RaiEdition")[:24],
            "font_path": lambda: next((p for p in (BASE / "ui" / "fonts" / "GreatVibes-Regular.ttf",
                                                   RES / "ui" / "fonts" / "GreatVibes-Regular.ttf") if p.exists()), None),
            "action": lambda aid: LOOP is not None and asyncio.run_coroutine_threadsafe(toast_action(aid), LOOP)}


async def handle_api(path: str, data: dict) -> dict:
    if path == "/api/test" and data.get("app") == "roblox":
        res = await roblox_test()
        event("ok" if res["ok"] else "bad", f"Roblox testi · {res['ms']} ms" if res["ok"] else f"Roblox testi başarısız · {res['status']}")
        return res
    if path == "/api/roblox/start":
        ok = await asyncio.to_thread(start_roblox)
        _proc_cache["t"] = 0
        event("ok" if ok else "bad", "Roblox köprüyle açıldı" if ok else "Roblox kurulu bulunamadı")
        return {"ok": ok}
    if path == "/api/roblox/stop":
        await asyncio.to_thread(stop_roblox)
        _proc_cache["t"] = 0
        event("info", "Roblox kapatıldı")
        return {"ok": True}
    if path == "/api/test":
        res = await self_test()
        event("ok" if res["ok"] else "bad", f"Bağlantı testi · {res['ms']} ms" if res["ok"] else f"Test başarısız · {res['status']}")
        return res
    if path == "/api/services":
        app = "roblox" if data.get("app") == "roblox" else "discord"
        res = await services_check(app)
        good = sum(r["ok"] for r in res)
        event("ok" if good == len(res) else "warn", f"{app.capitalize()} servis taraması · {good}/{len(res)} erişilebilir")
        return {"ok": True, "services": res}
    if path == "/api/discord/start":
        ok = await asyncio.to_thread(start_discord)
        _proc_cache["t"] = 0
        event("ok" if ok else "bad", "Discord köprüyle açıldı" if ok else "Discord kurulu bulunamadı")
        return {"ok": ok}
    if path == "/api/discord/stop":
        await asyncio.to_thread(stop_discord)
        _proc_cache["t"] = 0
        event("info", "Discord kapatıldı")
        return {"ok": True}
    if path == "/api/autostart":
        set_autostart(bool(data.get("on")))
        event("info", "Windows ile başlatma " + ("açıldı" if autostart_enabled() else "kapatıldı"))
        return {"ok": True, "autostart": autostart_enabled()}
    if path == "/api/browser":
        await asyncio.to_thread(set_browser, bool(data.get("on")))
        on = browser_enabled()
        event("info", "Tarayıcı desteği " + ("açıldı" if on else "kapatıldı"))
        return {"ok": True, "browser": on}
    if path == "/api/sites/add":
        d = clean_domain(str(data.get("domain", "")))
        if not d:
            return {"ok": False, "error": "Geçerli bir alan adı yaz (örnek: ornek.com)"}
        if d in CONFIG["sites"] or any(d == x or d.endswith("." + x) for x in DISCORD_DOMAINS + ROBLOX_DOMAINS):
            return {"ok": False, "error": "Bu site zaten listede"}
        if len(CONFIG["sites"]) >= 200:
            return {"ok": False, "error": "Liste dolu (200 site)"}
        res = await site_probe(d)
        CONFIG["sites"].append(d)
        save_config()
        SITE_ALERTS[:] = [a for a in SITE_ALERTS if a["domain"] != d]
        await asyncio.to_thread(set_browser, True)  # liste değişti: tarayıcılar PAC'i yeniden okusun
        event("ok" if res["ok"] else "warn", f"Site eklendi · {d}" + ("" if res["ok"] else " (köprüden ulaşılamadı)"))
        return {"ok": True, "site": res}
    if path == "/api/sites/remove":
        d = str(data.get("domain", ""))
        if d in CONFIG["sites"]:
            CONFIG["sites"].remove(d)
            save_config()
            if browser_enabled():
                await asyncio.to_thread(set_browser, True)
            event("info", f"Site kaldırıldı · {d}")
        return {"ok": True}
    if path == "/api/sites/test":
        d = str(data.get("domain", ""))
        if d not in CONFIG["sites"]:
            return {"ok": False}
        return {"ok": True, "site": await site_probe(d)}
    if path == "/api/strategy" and data.get("strategy") in STRATEGIES:
        known = next((i for i in STRAT_SCAN["items"] if i["s"] == data["strategy"]), None)
        if known and not known["ok"] and time.time() - STRAT_SCAN["t"] < 3600:
            return {"ok": False, "error": f"{STRAT_NAMES[data['strategy']]} senin hattında çalışmıyor"}
        CONFIG["strategy"] = data["strategy"]
        CONFIG["auto_heal"] = False  # elle seçildi: otomatik kapanır
        save_config()
        event("info", f"Yöntem elle seçildi · {STRAT_NAMES[data['strategy']]} · otomatik kapalı")
        return {"ok": True}
    if path == "/api/strategies/scan":
        items = await scan_strategies()
        good = sum(i["ok"] for i in items)
        cur = CONFIG["strategy"]
        best = _best(items)
        if data.get("pick") and best:  # kurulumda: hattın en hızlı yöntemiyle başla, otomatik açık
            CONFIG["strategy"], CONFIG["auto_heal"] = best["s"], True
            save_config()
            STATS.last_test_ok, STATS.last_test_ms = True, best["ms"]
            event("ok", f"Kurulum · en iyi yöntem {best['name']} · {best['ms']} ms")
        elif CONFIG.get("auto_heal", True) and best and not any(i["s"] == cur and i["ok"] for i in items):
            CONFIG["strategy"] = best["s"]
            save_config()
            event("warn", f"Yöntem taraması · {STRAT_NAMES[cur]} çalışmıyor → {best['name']} seçildi")
        else:
            event("ok" if good else "bad", f"Yöntem taraması · {good} / {len(items)} çalışıyor")
        return {"ok": True, "items": items, "strategy": CONFIG["strategy"]}
    if path == "/api/diag":
        return await diagnose()
    if path == "/api/diag/fix":
        fid = str(data.get("id", ""))
        if fid == "all":
            ids = [str(i) for i in (data.get("ids") or [])][:10]
            res = [await diag_fix(i) for i in ids]
            return {"ok": all(r["ok"] for r in res), "msg": " · ".join(r["msg"] for r in res)}
        return await diag_fix(fid)
    if path == "/api/dns":
        names = data.get("names") or []
        if isinstance(names, list):
            DNS_PUSH.update(t=time.time(), names={str(n).lower()[:253] for n in names[:3000]})
        return {"ok": True}
    if path == "/api/dns/kur":
        ok = await asyncio.to_thread(install_dns_helper)
        event("info" if ok else "bad", "DNS yardımcısı için Windows izni istendi" if ok else "DNS yardımcısı kurulamadı")
        return {"ok": ok}
    if path == "/api/alerts/ignore":
        d = str(data.get("domain", ""))
        SITE_ALERTS[:] = [a for a in SITE_ALERTS if a["domain"] != d]
        if d and d not in CONFIG["ignored"]:
            CONFIG["ignored"].append(d)
            save_config()
            event("info", f"{d} bir daha sorulmayacak")
        return {"ok": True}
    if path == "/api/apps/add":
        raw = str(data.get("path") or "") or await asyncio.to_thread(pick_exe)
        if not raw:
            return {"ok": False, "cancel": True}
        exe = Path(raw)
        if exe.suffix.lower() not in (".exe",) + SCRIPT_EXT or not exe.exists():
            return {"ok": False, "error": "Bir .exe ya da .py dosyası seç"}
        if exe.suffix.lower() in SCRIPT_EXT:
            stem = exe.parent.name if exe.stem.lower() in ("main", "bot", "app", "run", "start", "index", "__main__") else exe.stem
            name = stem.replace("-", " ").replace("_", " ").strip()[:40] or "Bot"
            if any(os.path.expandvars(a["path"]).lower() == str(exe).lower() for a in CONFIG["apps"]):
                return {"ok": False, "error": f"{name} zaten listede"}
            aid = re.sub(r"[^a-z0-9]+", "", name.lower())[:16] or "bot"
            while any(a["id"] == aid for a in CONFIG["apps"]) or aid in ("discord", "roblox"):
                aid += "x"
            CONFIG["apps"].append({"id": aid, "name": name, "path": str(exe)})
            save_config()
            py = find_python(exe, exe.suffix.lower() == ".pyw")
            event("ok" if py else "warn", f"Bot eklendi · {name}" + ("" if py else " · Python bulunamadı"))
            return {"ok": True, "id": aid, "name": name}
        if exe.name.lower() in ("discord.exe", "update.exe", "robloxplayerbeta.exe", "robloxplayerlauncher.exe"):
            return {"ok": False, "error": "Discord ve Roblox zaten listede"}
        if exe.name.lower() in ("steam.exe", "spotify.exe"):
            return {"ok": False, "error": "Steam ve Spotify'a dokunulmuyor"}
        known = next((n for n, p in KNOWN_APPS if os.path.expandvars(p).lower() == str(exe).lower()), None)
        name = known or exe.stem.replace("-", " ").replace("_", " ").title()
        if any(app_exe(a["path"]) == app_exe(str(exe)) for a in CONFIG["apps"]):
            return {"ok": False, "error": f"{name} zaten listede"}
        aid = re.sub(r"[^a-z0-9]+", "", name.lower())[:16] or "uyg"
        while any(a["id"] == aid for a in CONFIG["apps"]) or aid in ("discord", "roblox"):
            aid += "x"
        CONFIG["apps"].append({"id": aid, "name": name, "path": str(exe)})
        save_config()
        _found_cache["t"] = 0
        event("ok", f"Uygulama eklendi · {name}" + ("" if _is_chromium(exe) else " · proxy ayarını okuyorsa köprüden geçer"))
        return {"ok": True, "id": aid, "name": name}
    if path == "/api/apps/remove":
        aid = str(data.get("id", ""))
        a = next((x for x in CONFIG["apps"] if x["id"] == aid), None)
        if a:
            CONFIG["apps"].remove(a)
            save_config()
            _found_cache["t"] = 0
            event("info", f"Uygulama kaldırıldı · {a['name']}")
        return {"ok": True}
    if path == "/api/apps/start":
        aid = str(data.get("id", ""))
        if aid in ("discord", "roblox"):
            return await handle_api(f"/api/{aid}/start", {})
        a = next((x for x in CONFIG["apps"] if x["id"] == aid), None)
        if not a:
            return {"ok": False, "error": "Uygulama bulunamadı"}
        ok = await asyncio.to_thread(start_app, a)
        _proc_cache["t"] = 0
        event("ok" if ok else "bad", f"{a['name']} köprüyle açıldı" if ok else f"{a['name']} bulunamadı · kaldırılmış olabilir")
        return {"ok": ok}
    if path == "/api/apps/stop":
        a = next((x for x in CONFIG["apps"] if x["id"] == str(data.get("id", ""))), None)
        p = a and BOTS.pop(a["id"], None)
        if p:
            if p.poll() is None:
                await asyncio.to_thread(subprocess.run, ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                                        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            event("info", f"{a['name']} durduruldu")
            return {"ok": True}
        exe = a and app_exe(a["path"])
        if exe:
            await asyncio.to_thread(stop_app, exe)
            _proc_cache["t"] = 0
            event("info", f"{a['name']} kapatıldı")
        return {"ok": bool(exe)}
    if path == "/api/apps/shortcut":
        ok, name = await asyncio.to_thread(app_shortcut, str(data.get("id", "")))
        event("ok" if ok else "bad", f"Masaüstüne kısayol eklendi · {name}" if ok else "Kısayol oluşturulamadı")
        return {"ok": ok, "name": name}
    if path == "/api/setting" and data.get("key") in SETTING_NAMES:
        if data["key"] == "mini":
            return {"ok": set_mini(bool(data.get("on")))}
        CONFIG[data["key"]] = bool(data.get("on"))
        save_config()
        event("info", f"{SETTING_NAMES[data['key']]} " + ("açıldı" if CONFIG[data["key"]] else "kapatıldı"))
        return {"ok": True}
    if path == "/api/ready":
        async with _ready_lock:
            if data.get("refresh") or not _ready["items"] or time.time() - _ready["t"] > 600:
                _ready["items"] = list(await asyncio.gather(*(site_probe(d) for d in READY_SITES)))
                _ready["t"] = time.time()
        return {"ok": True, "t": _ready["t"], "items": _ready["items"]}
    return {"ok": False}


async def handle_ui(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        req = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        head = req.decode("latin-1").split("\r\n")
        method, path, _ = head[0].split(" ", 2)
        path = path.split("?", 1)[0]
        headers = {h.split(":", 1)[0].lower(): h.split(":", 1)[1].strip() for h in head[1:] if ":" in h}
        def send(code: int, ctype: str, payload: bytes) -> None:
            writer.write(f"HTTP/1.1 {code} OK\r\nContent-Type: {ctype}\r\nContent-Length: {len(payload)}\r\n"
                         "Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + payload)

        # DNS rebinding koruması: kötü niyetli bir site kendi alan adını 127.0.0.1'e çevirip panele
        # "aynı site" gibi istek atabilir (uygulama başlatma, ayar değiştirme). Sadece kendi adresimize cevap ver.
        if headers.get("host", "").lower() not in (f"127.0.0.1:{UI_PORT}", f"localhost:{UI_PORT}"):
            send(403, "text/plain", b"yasak")
            await writer.drain()
            return
        n = int(headers.get("content-length", 0) or 0)
        if n > 2_000_000:
            send(413, "text/plain", b"cok buyuk")
            await writer.drain()
            return
        body = await reader.readexactly(n) if n else b""

        if method == "GET" and path in ("/", "/index.html"):
            page = BASE / "ui" / "index.html"
            send(200, "text/html; charset=utf-8", (page if page.exists() else RES / "ui" / "index.html").read_bytes())
        elif method == "GET" and re.fullmatch(r"/fonts/[\w.-]+\.ttf", path):
            name = path.rsplit("/", 1)[1]
            font = next((p for p in (BASE / "ui" / "fonts" / name, RES / "ui" / "fonts" / name) if p.exists()), None)
            if font:
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: font/ttf\r\nContent-Length: {font.stat().st_size}\r\n"
                             "Cache-Control: max-age=31536000\r\nConnection: close\r\n\r\n".encode() + font.read_bytes())
            else:
                send(404, "text/plain", b"yok")
        elif method == "GET" and path == "/proxy.pac":
            send(200, "application/x-ns-proxy-autoconfig", pac_script())
        elif method == "GET" and path == "/api/status":
            send(200, "application/json", json.dumps(status()).encode())
        elif method == "POST" and path.startswith("/api/") and headers.get("x-rai") == "1":
            res = await handle_api(path, json.loads(body or b"{}"))
            send(200, "application/json", json.dumps(res).encode())
        else:
            send(404, "text/plain", b"yok")
        await writer.drain()
    except Exception as e:
        log.warning("ui hatası: %s", e)
    finally:
        writer.close()


async def ticker() -> None:
    n = 0
    while True:
        await asyncio.sleep(1)
        STATS.tick()
        n += 1
        if n % 30 == 0:
            STATS.persist()


WV2_ID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def webview2_version() -> str | None:
    """Kurulu WebView2 sürümü (Windows 10/11'de genelde hazır). Yoksa panel Edge penceresinde açılır."""
    for hive, path in ((winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WV2_ID}"),
                       (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WV2_ID}"),
                       (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{WV2_ID}")):
        try:
            with winreg.OpenKey(hive, path) as k:
                pv = winreg.QueryValueEx(k, "pv")[0]
                if pv and pv != "0.0.0.0":
                    return pv
        except OSError:
            continue
    return None


def open_panel() -> None:
    """(7) Panel kendi penceresinde (WebView2). Pencere programı yoksa eskisi gibi Edge'in uygulama penceresi."""
    url = f"http://{HOST}:{UI_PORT}/"
    host = BASE / "panel" / "RaiPanel.exe"
    if host.exists() and (BASE / "panel" / "WebView2Loader.dll").exists() and webview2_version():
        try:
            subprocess.Popen([str(host), url], cwd=str(host.parent), creationflags=subprocess.DETACHED_PROCESS)
            return
        except OSError as e:
            log.warning("panel penceresi açılamadı: %s", e)
    edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    if edge.exists():
        subprocess.Popen([str(edge), f"--app={url}", "--window-size=980,640", "--disable-extensions", "--disable-background-networking"],
                         creationflags=subprocess.DETACHED_PROCESS)
    else:
        os.startfile(url)


def _ask_running(path: str, data: dict, quiet: bool = False) -> None:
    req = urllib.request.Request(f"http://{HOST}:{UI_PORT}{path}", data=json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json", "X-Rai": "1"})
    try:
        NOPROXY.open(req, timeout=30).read()
    except Exception as e:
        if not quiet:
            log.warning("çalışan köprüye ulaşılamadı: %s", e)


def _start_menu() -> None:
    """Exe olarak çalışınca Başlat menüsünde 'RaiEdition Köprü' olsun."""
    if not FROZEN:
        return
    lnk = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "RaiEdition Köprü.lnk"
    if not lnk.exists():
        make_shortcut(lnk, sys.executable, "", f"{sys.executable},0", str(BASE))


async def main() -> None:
    if "--dns-yardimci" in sys.argv:
        await asyncio.to_thread(dns_helper_loop)
        return
    ac = sys.argv[sys.argv.index("--ac") + 1] if "--ac" in sys.argv[:-1] else None  # kısayoldan: bir uygulamayı köprüyle aç
    # --kurulum: kurulum ekranı başlatır; panel açılmaz, Discord'a dokunulmaz
    background = "--arka-plan" in sys.argv or ac is not None or "--kurulum" in sys.argv
    try:
        proxy = await asyncio.start_server(handle_proxy, HOST, PROXY_PORT)
        ui = await asyncio.start_server(handle_ui, HOST, UI_PORT)
    except OSError:
        # zaten çalışıyor: uygulamayı ona açtır ya da sadece paneli aç
        if ac:
            await asyncio.to_thread(_ask_running, "/api/apps/start", {"id": ac})
        elif not background:
            open_panel()
        return
    log.info("köprü başladı: proxy %s:%d, panel %s:%d", HOST, PROXY_PORT, HOST, UI_PORT)
    event("info", f"Köprü başladı · oturum #{STATS.sessions}")
    STATS.persist()
    asyncio.create_task(ticker())
    asyncio.create_task(prewarm())
    asyncio.create_task(watchdog())
    asyncio.create_task(bekci())
    asyncio.create_task(pinger())
    asyncio.create_task(site_watch())
    # Açılış kaydını sadece gerekince düzelt: gösterdiği exe silinmişse ya da geliştirme sürümüne (pythonw kopru.py)
    # bakıyorsa. Eskiden her çalışan kopya kaydı kendine çeviriyordu (test kopyası, elle çalıştırılan kopru.py).
    if autostart_enabled() and FROZEN:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                cur = winreg.QueryValueEx(k, RUN_NAME)[0]
            target = cur.split('"')[1] if cur.startswith('"') else cur.split(" ")[0]
            if cur != _launcher_cmd() and (not Path(target).exists() or Path(target).name.lower().startswith("python")):
                set_autostart(True)
                log.info("açılış kaydı bu exe'ye çevrildi (eskisi: %s)", cur)
        except (OSError, IndexError):
            pass
    asyncio.create_task(asyncio.to_thread(_start_menu))
    # Python programlarının Discord bağlantıları köprüden geçsin (bot SSL hatası olmasın)
    if await asyncio.to_thread(ensure_pythonpath, bool(CONFIG.get("py_hook", True))):
        event("info", "Python programları için Discord kancası " + ("kuruldu" if CONFIG.get("py_hook", True) else "kaldırıldı"))
    global MINI, LOOP
    LOOP = asyncio.get_running_loop()
    try:
        import mini
        MINI = mini.Mini(_mini_bridge())
        MINI.start_hotkey()
        if CONFIG.get("mini"):
            MINI.post("show")
    except Exception as e:
        log.warning("mini gösterge yok: %s", e)
    if ac:
        asyncio.create_task(handle_api("/api/apps/start", {"id": ac}))
    elif CONFIG.get("launch_discord_on_start") and "--arka-plan" in sys.argv:
        ok = await asyncio.to_thread(start_discord)
        if ok:
            event("ok", "Discord köprüyle açıldı")
    if not background:
        open_panel()
    SERVERS["Proxy"], SERVERS["Panel"] = proxy, ui
    asyncio.create_task(port_guard(handle_proxy, PROXY_PORT, "Proxy"))
    asyncio.create_task(port_guard(handle_ui, UI_PORT, "Panel"))
    await asyncio.Event().wait()  # sonsuza dek çalış; dinleyicileri port_guard ayakta tutar


SERVERS: dict = {}


async def port_alive(port: int) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(HOST, port), 1.5)
        w.close()
        return True
    except Exception:
        return False


async def reopen(handler, port: int, name: str) -> bool:
    try:
        SERVERS[name].close()
    except Exception:
        pass
    for _ in range(10):
        try:
            SERVERS[name] = await asyncio.start_server(handler, HOST, port)
            event("warn", f"{name} dinleyicisi düşmüştü · yeniden açıldı")
            return True
        except OSError:
            await asyncio.sleep(1)
    return False


async def port_guard(handler, port: int, name: str) -> None:
    """Dinleyici düşerse (ağ değişimi WinError 64 vb.) yeniden açar. Hem proxy hem panel portu için."""
    while True:
        await asyncio.sleep(3)
        if not await port_alive(port):
            await reopen(handler, port, name)


def run() -> None:
    # Windows'un varsayılan Proactor (IOCP) motoru bazı Windows 10 sistemlerinde bağlantı kabul ederken
    # "WinError 10014" verip dinleyiciyi düşürüyor (arkadaşın bilgisayarında panel hiç açılmadı).
    # Selector motoru her yerde sağlam; köprünün bağlantı sayısı için fazlasıyla yeterli.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(), loop_factory=factory)


if __name__ == "__main__":
    run()
